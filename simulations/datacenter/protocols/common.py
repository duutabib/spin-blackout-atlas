"""Pieces shared by every protocol: ground-truth monitor, client workload, node base."""
import bisect
import statistics
from collections import defaultdict

from datacenter import HIGH, LOW, OFF

NOOP = "noop"
QUORUM = lambda n: n // 2 + 1  # noqa: E731


class Monitor:
    """Ground truth, independent of what any node believes.

    A protocol reports `chosen(slot, value)` at the instant a value becomes
    chosen by the protocol's own definition (Synod: a quorum of live votes;
    Paxos: a quorum of acceptors accepted it in one ballot; Raft: the leader
    advanced commitIndex over it). Two different values chosen for one slot
    is an Agreement violation. A chosen value no client ever submitted is a
    Validity violation (it can only come from corrupted storage).
    """

    def __init__(self, sim, power):
        self.sim, self.power = sim, power
        self.up_at_issue = {}
        self.chosen = defaultdict(dict)       # slot -> {value: first time}
        self.issued = {}                      # cmd -> issue time
        self.committed = {}                   # cmd -> first time a client learned it
        self.commit_times = []
        self.up_tl = [(0.0, len(power.energy))]   # (time, nodes not Off)
        self.util_tl = [(0.0, True)]               # (time, utility grid up)
        power.listeners.append(self._on_power)

    def _on_power(self, kind, node, old, new):
        if kind == "energy" and (old == OFF) != (new == OFF):
            self.up_tl.append((self.sim.now, sum(e != OFF for e in self.power.energy)))
        elif kind == "utility":
            self.util_tl.append((self.sim.now, new))

    def issue(self, cmd):
        self.issued[cmd] = self.sim.now
        self.up_at_issue[cmd] = sum(e != OFF for e in self.power.energy)

    def choose(self, slot, value):
        self.chosen[slot].setdefault(value, self.sim.now)

    def ack(self, cmd, delay=0.0):
        if cmd in self.issued and cmd not in self.committed:
            t = self.sim.now + delay
            self.committed[cmd] = t
            self.commit_times.append(t)

    def agreement_violations(self):
        return [s for s, vals in self.chosen.items() if len(vals) > 1]

    def validity_violations(self):
        return [s for s, vals in self.chosen.items()
                if any(v != NOOP and v not in self.issued for v in vals)]

    def latencies(self, up=None):
        return [t - self.issued[c] for c, t in self.committed.items()
                if up is None or self.up_at_issue[c] == up]

    def pending(self):
        return len(self.issued) - len(self.committed)


class Workload:
    """Poisson arrival of client commands. Clients retransmit until acked."""

    RETRY = 0.5
    MAX_OUTSTANDING = 64     # client-side backpressure; arrivals beyond are rejected

    def __init__(self, cluster, monitor, submit):
        self.c, self.m, self.submit = cluster, monitor, submit
        self.seq = 0
        self.rejected = 0
        cluster.sim.at(cluster.sim.exp(1 / cluster.prof.cmd_rate), self._arrive)

    def _arrive(self):
        self.c.sim.at(self.c.sim.exp(1 / self.c.prof.cmd_rate), self._arrive)
        if len(self.m.issued) - len(self.m.committed) >= self.MAX_OUTSTANDING:
            self.rejected += 1
            return
        self.seq += 1
        cmd = f"c{self.seq}"
        self.m.issue(cmd)
        self._send(cmd)

    def _send(self, cmd):
        if cmd in self.m.committed:
            return
        self.submit(cmd)
        self.c.sim.at(self.RETRY, self._send, cmd)


class ProtoNode:
    """Wires a protocol node to its power supply, network port and disk."""

    def __init__(self, cluster, nid, garble=None):
        from datacenter import Storage
        self.c, self.id = cluster, nid
        self.sim, self.net = cluster.sim, cluster.net
        self.n = cluster.prof.n_nodes
        self.q = QUORUM(self.n)
        self.st = Storage(cluster.sim, cluster.prof, cluster.policy, cluster.power,
                          nid, cluster.stats, garble or (lambda k, v: v))
        self.inc = 0                     # incarnation; bumps on every crash
        cluster.net.handlers[nid] = self._recv
        cluster.power.listeners.append(self._power)

    @property
    def up(self):
        return self.c.power.energy[self.id] != OFF

    def _power(self, kind, node, old, new):
        if kind != "energy" or node != self.id:
            return
        if new == OFF:
            self.inc += 1
            self.st.on_off()
            self.on_crash()
        elif old == OFF and new == LOW:
            self.on_boot(self.st.recover())
        elif old == HIGH and new == LOW:
            inc = self.inc
            # Flush is its own step, a moment after the drop to battery.
            self.sim.at(0.001, self._flush_on_low, inc)

    def _flush_on_low(self, inc):
        if inc == self.inc and self.c.power.energy[self.id] == LOW:
            if self.st.on_low():
                self.on_flushed()

    def timer(self, delay, fn, *args):
        inc = self.inc
        self.sim.at(delay, lambda: inc == self.inc and self.up and fn(*args))

    def send(self, dst, msg, extra_delay=0.0):
        self.net.send(self.id, dst, msg, extra_delay)

    def broadcast(self, msg, extra_delay=0.0):
        for d in range(self.n):
            self.send(d, msg, extra_delay)

    # protocol hooks
    def on_crash(self): ...
    def on_boot(self, disk): ...
    def on_flushed(self): ...
    def _recv(self, msg): ...


# --------------------------------------------------------------------------
# Service metrics: what a user, an operator and a fleet planner would ask.
# --------------------------------------------------------------------------
WINDOW = 5.0
RECORD_BYTES = 256          # nominal size of one durable record
PAGE_BYTES = 4096           # an fsync rewrites at least one flash page
SAVE_BW = 200e6             # bytes/s a battery-out save can write (nominal)


def _intervals(tl, bad, end):
    """[(start, stop)] where predicate bad(value) holds, from a step timeline."""
    out, start = [], None
    for t, v in tl:
        if bad(v) and start is None:
            start = t
        elif not bad(v) and start is not None:
            out.append((start, t))
            start = None
    if start is not None:
        out.append((start, end))
    return out


def _touched(intervals, nb):
    ks = set()
    for a, b in intervals:
        ks.update(range(int(a // WINDOW), min(nb, int(-(-b // WINDOW)))))
    return ks


def service_metrics(m, prof, stats):
    D, nb, q = prof.duration, int(prof.duration // WINDOW), QUORUM(prof.n_nodes)
    live = {int(t // WINDOW) for t in m.commit_times if t < nb * WINDOW}
    noq = _intervals(m.up_tl, lambda up: up < q, D)
    qwin = [k for k in range(nb) if k not in _touched(noq, nb)]
    stalled = [k for k in qwin if k not in live]
    dead = nb - len(live)

    # recovery: quorum powered again -> first commit
    ct = sorted(m.commit_times)
    rec = []
    for i, (_, back) in enumerate(noq):
        if back >= D:
            continue
        nxt = noq[i + 1][0] if i + 1 < len(noq) else D
        j = bisect.bisect_left(ct, back)
        rec.append((ct[j] if j < len(ct) and ct[j] < nxt else nxt) - back)

    # service while the utility grid is down
    grid = _intervals(m.util_tl, lambda up: not up, D)
    gw = sorted(_touched(grid, nb))
    inside = [k for k in gw if any(a <= k * WINDOW and (k + 1) * WINDOW <= b for a, b in grid)]

    # acknowledged writes lost, duplicate commits
    slots_of = defaultdict(list)
    for s, vals in m.chosen.items():
        for v in vals:
            if v != NOOP:
                slots_of[v].append(s)
    clean = lambda s: len(m.chosen[s]) == 1  # noqa: E731
    # Acked write overwritten: the slot where a command was first chosen later
    # chose a different value, after the client had been told it committed.
    lost = 0
    for v, ss in slots_of.items():
        if v in m.committed:
            first = min(ss, key=lambda s: m.chosen[s][v])
            later = [t for w, t in m.chosen[first].items() if w != v and t > m.chosen[first][v]]
            lost += bool(later)
    dup = sum(1 for v, ss in slots_of.items() if v in m.issued and sum(clean(s) for s in ss) > 1)

    committed = max(1, len(m.committed))
    hours = D / 3600
    return {
        "acked_lost": lost,
        "duplicate_commits": dup,
        "quorum_availability": len([k for k in qwin if k in live]) / len(qwin) if qwin else None,
        "protocol_stall_min_per_day": len(stalled) * WINDOW / 60 / hours * 24,
        "power_outage_min_per_day": (dead - len(stalled)) * WINDOW / 60 / hours * 24,
        "recovery_p50_s": statistics.median(rec) if rec else None,
        "recovery_max_s": max(rec) if rec else None,
        "quorum_losses": len(noq),
        "grid_outage_min": sum(b - a for a, b in grid) / 60,
        "grid_ride_through": sum(k in live for k in inside) / len(inside) if inside else None,
        "writes_lost_at_power_off": stats.lost_at_off,
        "final_save_max_records": stats.final_save_max,
        "final_save_holdup_ms": (1000 * (prof.fsync_latency + stats.final_save_max * RECORD_BYTES / SAVE_BW)
                                 if stats.final_save_max else None),
        "ups_runtime_s": prof.ups_runtime,
        "disk_kib_per_commit": (stats.fsyncs * PAGE_BYTES + stats.records_written * RECORD_BYTES) / 1024 / committed,
        "records_written_per_commit": stats.records_written / committed,
    }
