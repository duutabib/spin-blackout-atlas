"""SynodEnergy: the protocol in spec0/SynodEnergySpec.tla, run on the datacenter.

Each client command opens a fresh single-decree Synod instance ("slot").
Every sim step that touches a slot is exactly one action of the spec:

    spec action            sim event
    -----------            ---------
    Vote(n, v)             node n receives a client proposal and votes
    Decide                 a quorum of live votes exists for the slot
    EnergyStep High->Low   rack loses feed, node switches to UPS
    EnergyStep Low->Off    UPS exhausted: atomic emergency persist + amnesia
    EnergyUp   Off->Low    node boots, vote := LastGoodVote(stable)
    EnergyUp   Low->High   feed back and settled
    Flush / FlushCorrupt   voluntary flush on entering Low (torn or not)
    FlushSilentCorrupt
    EnterGood / EnterBad   site bus gains / loses every source

The spec is a shared-memory abstraction (no Prepare/Promise, no ballots
beyond 0/1), so Decide reads live votes directly; network latency only
affects when proposals arrive and when the client hears the outcome.

`TraceRecorder` projects each sampled slot onto the spec's variables after
every step, so TLC can check that the run is a behavior of the spec.
"""
from .common import Monitor, ProtoNode

NULL = "NULL"


class SynodNode(ProtoNode):
    def __init__(self, cluster, nid, group):
        self.g = group
        super().__init__(cluster, nid, garble=group.garble)
        self.st.on_write = lambda: group.step(None)
        self.votes = {}          # slot -> value   (spec: vote[n], maxBal[n] = vote # NULL)
        self.true_vote = {}      # slot -> value   (ghost: spec trueVote[n])

    def _recv(self, msg):
        _, slot, value = msg
        if slot in self.votes:                              # Vote guard: vote[n] = NULL
            return
        self.votes[slot] = value
        self.true_vote[slot] = value
        delay = self.st.put(slot, value)
        self.g.step(slot)                                   # Vote
        self.g.check(slot, ack_delay=delay + self.net.latency())

    def on_crash(self):
        self.votes = {}

    def on_boot(self, disk):
        self.votes = dict(disk)                             # LastGoodVote
        slots = list(disk)
        self.sim.at(0.0, lambda: [self.g.check(s, ack_delay=self.net.latency()) for s in slots])

    def on_flushed(self):
        self.g.step(None)


class SynodGroup:
    node_cls = SynodNode

    def __init__(self, cluster, trace_slots=150, trace_len=80, record=False):
        self.c, self.sim = cluster, cluster.sim
        self.m = Monitor(cluster.sim, cluster.power)
        self.proposals = {}      # slot -> tuple of client commands (<= 2)
        self.decided = {}        # slot -> value
        self.open = set()        # undecided slots clients are still pushing
        self.nodes = [self.node_cls(cluster, i, self) for i in range(cluster.prof.n_nodes)]
        self.rec = TraceRecorder(self, trace_slots if record else 0, trace_len)
        cluster.power.listeners.append(lambda *a: self.rec.snapshot())
        self.next_slot = 0
        self.outstanding = 0
        self.rejected = 0
        self.max_outstanding = 64
        self._start()

    def _start(self):
        self.sim.at(self.sim.exp(1 / self.c.prof.cmd_rate), self._arrive)
        self.sim.at(0.25, self._retransmit)

    # workload ------------------------------------------------------------
    def _arrive(self):
        self.sim.at(self.sim.exp(1 / self.c.prof.cmd_rate), self._arrive)
        if self.outstanding >= self.max_outstanding:
            self.rejected += 1
            return
        cmd = f"c{len(self.m.issued) + 1}"
        self.m.issue(cmd)
        self.outstanding += 1
        cmds = [cmd]
        if self.sim.chance(self.c.prof.contention):     # another client races this slot
            rival = f"c{len(self.m.issued) + 1}"
            self.m.issue(rival)
            self.outstanding += 1
            cmds.append(rival)
        self._open_slot(cmds)

    def _open_slot(self, cmds):
        slot = self.next_slot
        self.next_slot += 1
        self.proposals[slot] = tuple(cmds)
        self.open.add(slot)
        self.rec.start(slot)
        self._push(slot)

    def _push(self, slot):
        # Each proposer sends to every node; arrival order at a node decides its vote.
        for cmd in self.proposals[slot]:
            for n in range(self.c.prof.n_nodes):
                self.c.net.send(None, n, ("propose", slot, cmd))

    def _retransmit(self):
        for slot in list(self.open):
            for cmd in self.proposals[slot]:
                for node in self.nodes:
                    if slot not in node.votes:
                        self.c.net.send(None, node.id, ("propose", slot, cmd))
        self.sim.at(0.5, self._retransmit)

    # spec actions ----------------------------------------------------------
    def step(self, slot):
        self.rec.snapshot()

    def check(self, slot, ack_delay=0.0):
        counts = {}
        for node in self.nodes:
            if node.up and slot in node.votes:
                v = node.votes[slot]
                counts[v] = counts.get(v, 0) + 1
        q = self.c.prof.n_nodes // 2 + 1
        winners = [v for v, k in counts.items() if k >= q]
        for v in winners:
            self.m.choose(slot, v)
        if winners and slot not in self.decided:
            v = winners[0]
            self.decided[slot] = v                       # Decide
            self.rec.snapshot()
            self.open.discard(slot)
            self._settle(slot, v, ack_delay)

    def _settle(self, slot, v, ack_delay):
        for cmd in self.proposals[slot]:
            self.outstanding -= 1
            if cmd == v:
                self.m.ack(cmd, ack_delay)
            elif cmd not in self.m.committed:
                # Lost the race: the rival client retries in a new slot.
                self.outstanding += 1
                self._open_slot([cmd])
                if self.sim.chance(self.c.prof.stale_p):
                    # ...but a stale copy of it never heard the outcome and
                    # keeps pushing the old proposal. The spec's Vote is
                    # unconstrained, so this is within its behaviors.
                    self._stale(slot, cmd, self.sim.now + self.c.prof.stale_window)

    def _stale(self, slot, cmd, until):
        if self.sim.now > until:
            return
        for node in self.nodes:
            if slot not in node.votes:
                self.c.net.send(None, node.id, ("propose", slot, cmd))
        self.sim.at(0.5, self._stale, slot, cmd, until)

    def garble(self, slot, value):
        return self.sim.rng.choice(self.rec.value_universe(slot))

    def summary(self):
        return {"rejected": self.rejected}


class TraceRecorder:
    """Records per-slot projections of the run onto SynodEnergySpec's variables."""

    def __init__(self, group, max_slots, max_len):
        self.g = group
        self.max_slots, self.max_len = max_slots, max_len
        self.traces = {}         # slot -> [state dict]
        self.active = set()

    def start(self, slot):
        if not self.max_slots:
            return
        # Sample slots spread across the run, not just the first few seconds.
        spread = max(1, int(self.g.c.prof.duration * self.g.c.prof.cmd_rate / self.max_slots))
        if slot % spread == 0 and len(self.traces) < self.max_slots:
            self.traces[slot] = []
            self.active.add(slot)
            self._append(slot)

    def snapshot(self):
        for slot in list(self.active):
            self._append(slot)

    def value_universe(self, slot):
        props = list(self.g.proposals[slot])
        if len(props) < 2:
            props.append(f"forged{slot}")    # a value no client ever proposed
        return props

    def label(self, slot, v):
        if v is None:
            return NULL
        uni = self.value_universe(slot)
        return "v1" if v == uni[0] else "v2"

    def _append(self, slot):
        from datacenter import CORRUPT
        g, nodes = self.g, self.g.nodes
        names = [f"n{i + 1}" for i in range(len(nodes))]

        def stable(node):
            raw = node.st.raw(slot)
            return "CORRUPT" if raw is CORRUPT else self.label(slot, raw)

        state = {
            "vote": {nm: self.label(slot, nd.votes.get(slot)) for nm, nd in zip(names, nodes)},
            "maxBal": {nm: int(slot in nd.votes) for nm, nd in zip(names, nodes)},
            "energy": dict(zip(names, g.c.power.energy)),
            "decided": slot in g.decided,
            "decisionVal": self.label(slot, g.decided.get(slot)),
            "regime": g.c.power.regime,
            "stable": {nm: stable(nd) for nm, nd in zip(names, nodes)},
            "trueVote": {nm: self.label(slot, nd.true_vote.get(slot)) for nm, nd in zip(names, nodes)},
        }
        tr = self.traces[slot]
        if not tr or tr[-1] != state:
            tr.append(state)
            if len(tr) >= self.max_len:
                self.active.discard(slot)
