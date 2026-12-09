"""Multi-Paxos (stable leader, one Phase 1 per leadership, Phase 2 per slot).

Acceptor durable state, written through the node's Storage policy before
any reply that depends on it:
    "promised"      -> ballot
    ("acc", slot)   -> (ballot, value)
    ("chosen", slot)-> value      learned decisions, batched once per second so
                                  a full-site restart does not re-propose history

Ballots are (round, node id) tuples. Ground truth "chosen" is Lamport's
definition: a quorum of acceptors accepted (ballot, value) for the slot.
"""
from collections import defaultdict

from .common import NOOP, Monitor, ProtoNode, Workload

ZERO = (0, -1)
HB, RESEND = 0.1, 0.25


class PaxosNode(ProtoNode):
    def __init__(self, cluster, nid, group):
        self.g = group
        super().__init__(cluster, nid, garble=_garble)
        self._reset_volatile()
        self.promised, self.accepted = ZERO, {}
        self.timer(self.sim.uniform(0, HB), self._tick)

    # lifecycle -----------------------------------------------------------
    def _reset_volatile(self):
        self.learned = {}
        self.unsaved = {}
        self.last_save = self.sim.now
        self.lo = 0                      # first slot not known chosen
        self.cmd_slot = {}
        self.leading = False
        self.ballot = ZERO
        self.max_round = 0
        self.p1 = None                   # {src: (accepted, learned)} while campaigning
        self.p2 = defaultdict(set)
        self.inflight = {}               # slot -> (value, last send time)
        self.next_slot = 0
        self.last_heard = self.sim.now
        self.timeout = self.sim.uniform(0.3, 0.6)

    def on_crash(self):
        self._reset_volatile()
        self.promised, self.accepted = ZERO, {}

    def on_boot(self, disk):
        self._reset_volatile()
        self.promised = disk.get("promised", ZERO)
        self.accepted = {k[1]: v for k, v in disk.items() if isinstance(k, tuple) and k[0] == "acc"}
        self.max_round = self.promised[0]
        for k, v in disk.items():
            if isinstance(k, tuple) and k[0] == "chosen":
                self._learn(k[1], v)
        self.unsaved = {}
        self.timer(self.sim.uniform(0, HB), self._tick)

    # timers ----------------------------------------------------------------
    def _tick(self):
        now = self.sim.now
        if self.unsaved and now - self.last_save >= 1.0:
            self.st.put_many([(("chosen", s), v) for s, v in self.unsaved.items()])
            self.unsaved, self.last_save = {}, now
        if self.leading:
            self.broadcast(("hb", self.ballot))
            for s, (v, t) in list(self.inflight.items()):
                if now - t > RESEND:
                    self._propose(s, v)
        elif now - self.last_heard > self.timeout:
            self._campaign()
        self.timer(HB, self._tick)

    def _campaign(self):
        self.max_round = max(self.max_round, self.promised[0]) + 1
        self.ballot = (self.max_round, self.id)
        self.p1 = {}
        self.last_heard = self.sim.now
        self.timeout = self.sim.uniform(0.3, 0.6)
        self.broadcast(("prepare", self.ballot, self.lo))

    # helpers ---------------------------------------------------------------
    def _learn(self, s, v):
        if s in self.learned:
            return
        self.learned[s] = v
        self.unsaved[s] = v
        self.cmd_slot[v] = s
        self.inflight.pop(s, None)
        while self.lo in self.learned:
            self.lo += 1

    def _propose(self, s, v):
        self.inflight[s] = (v, self.sim.now)
        self.cmd_slot.setdefault(v, s)
        self.broadcast(("accept", self.ballot, s, v))

    def _step_down(self, seen):
        self.max_round = max(self.max_round, seen[0])
        self.leading, self.p1 = False, None
        self.inflight.clear()
        self.last_heard = self.sim.now

    # messages --------------------------------------------------------------
    def _recv(self, msg):
        kind = msg[0]
        getattr(self, "_on_" + kind)(*msg[1:])

    def _on_cmd(self, cmd):
        if not self.leading:
            return
        s = self.cmd_slot.get(cmd)
        if s is not None:
            if s in self.learned:
                self.g.m.ack(cmd, self.net.latency())
            return
        s = self.next_slot
        self.next_slot += 1
        self._propose(s, cmd)

    def _on_hb(self, b):
        if b >= self.promised:
            self.last_heard = self.sim.now
            self.max_round = max(self.max_round, b[0])
            if self.leading and b > self.ballot:
                self._step_down(b)

    def _on_prepare(self, b, lo):
        if b > self.promised:
            self.promised = b
            self.max_round = max(self.max_round, b[0])
            self.last_heard = self.sim.now
            if self.leading and b > self.ballot:
                self._step_down(b)
            d = self.st.put("promised", b)
            acc = {s: bv for s, bv in self.accepted.items() if s >= lo and s not in self.learned}
            lrn = {s: v for s, v in self.learned.items() if s >= lo}
            self.send(b[1], ("promise", b, self.id, acc, lrn), extra_delay=d)
        else:
            self.send(b[1], ("nack", b, self.promised))

    def _on_promise(self, b, src, acc, lrn):
        if self.p1 is None or b != self.ballot or self.leading:
            return
        self.p1[src] = (acc, lrn)
        if len(self.p1) < self.q:
            return
        # Phase 1 complete: adopt chosen values, re-propose the highest-ballot
        # accepted value for every other slot, fill gaps with no-ops.
        best = {}
        for acc, lrn in self.p1.values():
            for s, v in lrn.items():
                self._learn(s, v)
            for s, (bb, v) in acc.items():
                if s not in best or bb > best[s][0]:
                    best[s] = (bb, v)
        self.leading, self.p1 = True, None
        top = max([self.lo - 1, *best, *self.learned], default=-1)
        for s in range(self.lo, top + 1):
            if s not in self.learned:
                self._propose(s, best[s][1] if s in best else NOOP)
        self.next_slot = top + 1
        self.broadcast(("hb", self.ballot))

    def _on_nack(self, b, promised):
        if b == self.ballot:
            self._step_down(promised)

    def _on_accept(self, b, s, v):
        if b >= self.promised:
            self.last_heard = self.sim.now
            if self.leading and b > self.ballot:
                self._step_down(b)
            items = []
            if self.accepted.get(s) != (b, v):     # retransmit of what we hold: no write
                items.append((("acc", s), (b, v)))
            if b != self.promised:
                items.append(("promised", b))
            self.promised = b
            self.accepted[s] = (b, v)
            d = self.st.put_many(items)
            self.g.accepted(s, b, v, self.id)
            self.send(b[1], ("accepted", b, s, self.id), extra_delay=d)
        else:
            self.send(b[1], ("nack", b, self.promised))

    def _on_accepted(self, b, s, src):
        if not self.leading or b != self.ballot or s not in self.inflight:
            return
        self.p2[(s, b)].add(src)
        if len(self.p2[(s, b)]) >= self.q:
            v = self.inflight[s][0]
            self._learn(s, v)
            self.broadcast(("learn", s, v))
            if v != NOOP:
                self.g.m.ack(v, self.net.latency())

    def _on_learn(self, s, v):
        self._learn(s, v)


def _garble(key, value):
    if isinstance(key, tuple) and key[0] == "acc":
        return (value[0], "garbage")
    return value


class PaxosGroup:
    def __init__(self, cluster):
        self.c = cluster
        self.m = Monitor(cluster.sim, cluster.power)
        self._acc = defaultdict(set)     # (slot, ballot, value) -> acceptors
        self.nodes = [PaxosNode(cluster, i, self) for i in range(cluster.prof.n_nodes)]
        self.w = Workload(cluster, self.m, self._submit)

    def _submit(self, cmd):
        for n in range(self.c.prof.n_nodes):
            self.c.net.send(None, n, ("cmd", cmd))

    def accepted(self, s, b, v, node):
        k = (s, b, v)
        self._acc[k].add(node)
        if len(self._acc[k]) >= self.c.prof.n_nodes // 2 + 1:
            self.m.choose(s, v)

    def summary(self):
        return {"rejected": self.w.rejected}
