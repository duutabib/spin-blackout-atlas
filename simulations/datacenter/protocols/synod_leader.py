"""SynodEnergy with a leader: the same spec, one proposer at a time.

Plain SynodEnergy lets every client propose into a slot. When two rivals
split the two live votes 1-1, the spec has no way to retry (ballots are only
0/1), so the slot waits for the third node. Here clients send commands to a
leader, and only the leader proposes. Each slot gets exactly one value, so
any two live nodes decide it.

What is added, outside the spec:
    election      heartbeats every 0.1 s; a node that hears none for
                  0.3-0.6 s declares itself leader with epoch (clock, id).
                  A higher epoch makes a leader step down. Nothing is
                  persisted and there is no Prepare phase.
    slot space    each leader opens slots only in its own epoch's range
                  (here: fresh slot numbers from the group), so two leaders
                  that overlap during a failover never share a slot.
    re-drive      the leader re-sends every undecided slot to nodes that
                  have not voted, including slots of a leader that died.

What is unchanged: Vote, Decide and the energy/persistence actions. The
leader only restricts which Vote(n, v) steps happen (one v per slot), so
every run is still a behavior of SynodEnergySpec and the TLC trace check
applies as is. Safety is the spec's; the leader buys liveness.
"""
from .common import Workload
from .synod import SynodGroup, SynodNode

HB, RESEND = 0.1, 0.25


class SynodLeaderNode(SynodNode):
    def __init__(self, cluster, nid, group):
        super().__init__(cluster, nid, group)
        self._reset_leader()
        self.timer(self.sim.uniform(0, HB), self._tick)

    def _reset_leader(self):
        self.leading = False
        self.epoch = (0.0, -1)
        self.known = (0.0, -1)           # highest epoch heard
        self.last_heard = self.sim.now
        self.timeout = self.sim.uniform(0.3, 0.6)
        self.cmd_slot = {}               # leader's in-memory dedupe of client retries
        self.sent = {}                   # slot -> last re-drive time

    def on_crash(self):
        super().on_crash()
        self._reset_leader()

    def on_boot(self, disk):
        super().on_boot(disk)
        self._reset_leader()
        self.timer(self.sim.uniform(0, HB), self._tick)

    def _tick(self):
        now = self.sim.now
        if self.leading:
            self.broadcast(("hb", self.epoch))
            for slot in list(self.g.open):
                if now - self.sent.get(slot, -1.0) > RESEND:
                    self.sent[slot] = now
                    v = self.g.proposals[slot][0]
                    for node in self.g.nodes:
                        if slot not in node.votes:
                            self.send(node.id, ("propose", slot, v))
        elif now - self.last_heard > self.timeout:
            self.epoch = self.known = (now, self.id)
            self.leading = True
            self.broadcast(("hb", self.epoch))
        self.timer(HB, self._tick)

    def _recv(self, msg):
        kind = msg[0]
        if kind == "propose":
            super()._recv(msg)
        elif kind == "hb":
            e = msg[1]
            if e >= self.known:
                self.known = e
                self.last_heard = self.sim.now
                self.timeout = self.sim.uniform(0.3, 0.6)
                if self.leading and e > self.epoch:
                    self.leading = False
        elif kind == "cmd":
            self._on_cmd(msg[1])

    def _on_cmd(self, cmd):
        if not self.leading:
            return
        s = self.cmd_slot.get(cmd)
        if s is not None and self.g.decided.get(s, cmd) == cmd:
            return                       # in flight, or already decided for it
        slot = self.g.new_slot(cmd)
        self.cmd_slot[cmd] = slot
        self.sent[slot] = self.sim.now
        self.broadcast(("propose", slot, cmd))


class SynodLeaderGroup(SynodGroup):
    node_cls = SynodLeaderNode

    def _start(self):
        self.w = Workload(self.c, self.m, self._submit)

    def _submit(self, cmd):
        for n in range(self.c.prof.n_nodes):
            self.c.net.send(None, n, ("cmd", cmd))

    def new_slot(self, cmd):
        slot = self.next_slot
        self.next_slot += 1
        self.proposals[slot] = (cmd,)
        self.open.add(slot)
        self.rec.start(slot)
        return slot

    def check(self, slot, ack_delay=0.0):
        # One extra hop: the vote reaches the leader, which answers the client.
        super().check(slot, ack_delay + (self.c.net.latency() if slot not in self.decided else 0.0))

    def _settle(self, slot, v, ack_delay):
        if v in self.proposals[slot]:
            self.m.ack(v, ack_delay)
        # A garbled value was chosen instead: the client keeps retrying and the
        # leader (or its successor) opens a new slot for the command.

    def summary(self):
        return {"rejected": self.w.rejected}
