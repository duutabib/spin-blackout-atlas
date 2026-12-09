"""Raft (election + log replication, no snapshots or membership change).

Durable state, written through the node's Storage policy before any reply
that depends on it (Raft paper, Figure 2, "Persistent state on all servers"):
    "meta"         -> (currentTerm, votedFor)
    ("log", i)     -> (term, command)          1-based index

Ground truth "chosen" is the leader advancing commitIndex over an entry.
State Machine Safety is violated if two different commands are ever
committed at the same index.
"""
from .common import NOOP, Monitor, ProtoNode, Workload

HB = 0.1
MAX_BATCH = 256


class RaftNode(ProtoNode):
    def __init__(self, cluster, nid, group):
        self.g = group
        super().__init__(cluster, nid, garble=_garble)
        self.term, self.voted, self.log = 0, None, []
        self._reset_volatile()
        self.timer(HB, self._tick)

    def _reset_volatile(self):
        self.role = "follower"
        self.commit = 0
        self.votes = set()
        self.next, self.match = {}, {}
        self.cmd_index = {}
        for i, (_, c) in enumerate(self.log, 1):
            self.cmd_index[c] = i
        self._arm_election()

    def _arm_election(self):
        self.deadline = self.sim.now + self.sim.uniform(0.3, 0.6)

    def on_crash(self):
        self.term, self.voted, self.log = 0, None, []
        self._reset_volatile()

    def on_boot(self, disk):
        self.term, self.voted = disk.get("meta", (0, None))
        self.log = []
        while ("log", len(self.log) + 1) in disk:
            self.log.append(disk[("log", len(self.log) + 1)])
        for k in disk:                   # drop anything past a torn/missing record
            if isinstance(k, tuple) and k[1] > len(self.log):
                self.st.delete(k)
        self._reset_volatile()
        self.timer(HB, self._tick)

    # helpers ---------------------------------------------------------------
    def _last(self):
        return len(self.log), (self.log[-1][0] if self.log else 0)

    def _persist_meta(self):
        return self.st.put("meta", (self.term, self.voted))

    def _become_follower(self, term):
        if term > self.term:
            self.term, self.voted = term, None
        self.role = "follower"
        self._arm_election()

    def _append(self, cmd):
        self.log.append((self.term, cmd))
        self.cmd_index[cmd] = len(self.log)
        self.match[self.id] = len(self.log)
        return self.st.put(("log", len(self.log)), (self.term, cmd))

    def _replicate(self, to, extra=0.0):
        nxt = self.next.get(to, len(self.log) + 1)
        prev = nxt - 1
        prev_term = self.log[prev - 1][0] if prev > 0 else 0
        entries = self.log[prev:prev + MAX_BATCH]
        self.send(to, ("ae", self.term, self.id, prev, prev_term, entries, self.commit), extra)

    # timers ----------------------------------------------------------------
    def _tick(self):
        if self.role == "leader":
            for f in range(self.n):
                if f != self.id:
                    self._replicate(f)
        elif self.sim.now >= self.deadline:
            self.role = "candidate"
            self.term += 1
            self.voted = self.id
            self.votes = {self.id}
            self._arm_election()
            d = self._persist_meta()
            n, t = self._last()
            for f in range(self.n):
                if f != self.id:
                    self.send(f, ("rv", self.term, self.id, n, t), d)
        self.timer(HB, self._tick)

    # messages --------------------------------------------------------------
    def _recv(self, msg):
        getattr(self, "_on_" + msg[0])(*msg[1:])

    def _on_cmd(self, cmd):
        if self.role != "leader":
            return
        i = self.cmd_index.get(cmd)
        if i is not None:
            if i <= self.commit:
                self.g.m.ack(cmd, self.net.latency())
            return
        d = self._append(cmd)
        for f in range(self.n):
            if f != self.id:
                self._replicate(f, d)

    def _on_rv(self, term, cand, last_idx, last_term):
        changed = term > self.term
        if changed:
            self._become_follower(term)
        my_idx, my_term = self._last()
        ok = (term == self.term and self.voted in (None, cand)
              and (last_term, last_idx) >= (my_term, my_idx))
        if ok:
            self.voted = cand
            self._arm_election()
        d = self._persist_meta() if ok or changed else 0.0
        self.send(cand, ("rvr", self.term, ok, self.id), d)

    def _on_rvr(self, term, granted, src):
        if term > self.term:
            self._become_follower(term)
            self._persist_meta()
            return
        if self.role != "candidate" or term != self.term or not granted:
            return
        self.votes.add(src)
        if len(self.votes) >= self.q:
            self.role = "leader"
            self.next = {f: len(self.log) + 1 for f in range(self.n)}
            self.match = {f: 0 for f in range(self.n)}
            d = self._append(NOOP)           # commit an entry of the new term
            for f in range(self.n):
                if f != self.id:
                    self._replicate(f, d)

    def _on_ae(self, term, leader, prev, prev_term, entries, leader_commit):
        if term < self.term:
            self.send(leader, ("aer", self.term, False, 0, self.id))
            return
        changed = term > self.term
        self._become_follower(term)
        if prev > len(self.log) or (prev > 0 and self.log[prev - 1][0] != prev_term):
            hint = min(len(self.log), prev - 1)
            d = self._persist_meta() if changed else 0.0
            self.send(leader, ("aer", self.term, False, hint, self.id), d)
            return
        writes = []
        for k, e in enumerate(entries):
            i = prev + 1 + k
            if i <= len(self.log) and self.log[i - 1][0] != e[0]:
                for j in range(i, len(self.log) + 1):
                    self.st.delete(("log", j))
                    self.cmd_index.pop(self.log[j - 1][1], None)
                del self.log[i - 1:]
            if i > len(self.log):
                self.log.append(e)
                self.cmd_index[e[1]] = i
                writes.append((("log", i), e))
        if changed:
            writes.append(("meta", (self.term, self.voted)))
        d = self.st.put_many(writes)
        match = prev + len(entries)
        self.commit = max(self.commit, min(leader_commit, match))
        self.send(leader, ("aer", self.term, True, match, self.id), d)

    def _on_aer(self, term, ok, idx, src):
        if term > self.term:
            self._become_follower(term)
            self._persist_meta()
            return
        if self.role != "leader" or term != self.term:
            return
        if ok:
            self.match[src] = max(self.match.get(src, 0), idx)
            self.next[src] = self.match[src] + 1
            self._advance_commit()
            if self.next[src] <= len(self.log):
                self._replicate(src)
        else:
            self.next[src] = max(1, min(self.next.get(src, 1) - 1, idx + 1))
            self._replicate(src)

    def _advance_commit(self):
        for N in range(len(self.log), self.commit, -1):
            if self.log[N - 1][0] != self.term:
                break
            if sum(1 for f in range(self.n) if self.match.get(f, 0) >= N) >= self.q:
                for i in range(self.commit + 1, N + 1):
                    cmd = self.log[i - 1][1]
                    self.g.m.choose(i, cmd)
                    if cmd != NOOP:
                        self.g.m.ack(cmd, self.net.latency())
                self.commit = N
                return


def _garble(key, value):
    if isinstance(key, tuple) and key[0] == "log":
        return (value[0], "garbage")
    return value


class RaftGroup:
    def __init__(self, cluster):
        self.c = cluster
        self.m = Monitor(cluster.sim, cluster.power)
        self.nodes = [RaftNode(cluster, i, self) for i in range(cluster.prof.n_nodes)]
        self.w = Workload(cluster, self.m, self._submit)

    def _submit(self, cmd):
        for n in range(self.c.prof.n_nodes):
            self.c.net.send(None, n, ("cmd", cmd))

    def summary(self):
        return {"rejected": self.w.rejected}
