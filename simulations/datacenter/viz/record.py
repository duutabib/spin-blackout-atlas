"""Record one simulated run as a timeline the web viewer can play back.

The simulator itself is untouched: the recorder wraps instance methods
(Power._reconcile, Storage.put/flush/on_off, Monitor.choose/ack, node
on_crash/on_boot) and samples state on its own timer. None of the wrappers
draw from the simulation's random streams, so a recorded run is the same
run that `run.py` would produce for the same (protocol, policy, profile, seed).

The power schedule comes from its own forked stream, so all three
protocols see identical outages for a given seed and profile.
"""
import statistics
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from datacenter import HIGH, LOW, OFF, POLICIES, PROFILES, build  # noqa: E402
from engine import Sim  # noqa: E402
from protocols.common import NOOP, service_metrics  # noqa: E402
from protocols.paxos import PaxosGroup  # noqa: E402
from protocols.raft import RaftGroup  # noqa: E402
from protocols.synod import SynodGroup  # noqa: E402
from protocols.synod_leader import SynodLeaderGroup  # noqa: E402
from run import pct  # noqa: E402

PROTOCOLS = ("synod", "synod-leader", "paxos", "raft")
SYNODS = ("synod", "synod-leader")
MAX_EVENTS = 1500
MAX_VIOLATION_EVENTS = 60

POLICY_TEXT = {
    "sync": "Write-through with fsync before every reply. This is the textbook assumption for Raft and Paxos.",
    "volatile": "Writes go to page cache only, with background writeback every few seconds. Power loss drops anything not yet written back.",
    "plp": "The spec's design: no fsync on the hot path, a flush on dropping to battery, and an atomic save when the battery runs out. The save always lands.",
    "plp-lossy": "Same as plp, but the final save lands only with probability p_plp_ok. The current spec doesn't model this failure.",
}


def _name(n):
    return f"n{n + 1}"


def _size(proto, node):
    if proto == "raft":
        return len(node.log)
    if proto == "paxos":
        return len(node.accepted)
    return len(node.votes)


def _unit(proto):
    return {"raft": "log entries", "paxos": "accepted slots"}.get(proto, "votes")


def _role(proto, node, power):
    if power.energy[node.id] == OFF:
        return "x"
    if proto == "raft":
        return node.role[0]                      # l / c / f
    if proto == "paxos":
        return "l" if node.leading else ("c" if node.p1 is not None else "f")
    if proto == "synod-leader":
        return "l" if node.leading else "f"
    return "v"


def profile_params(prof):
    d = asdict(prof)
    return {k: v for k, v in d.items() if k != "name"}


def record(proto, policy, profile, seed=1, duration=None, tick=1.0, with_power=True, traces=False, overrides=None):
    prof = PROFILES[profile]
    if duration:
        prof = prof.with_(duration=float(duration))
    if overrides:
        prof = prof.with_(**overrides)
    sim = Sim(seed)
    cluster = build(sim, prof, policy)
    power, stats = cluster.power, cluster.stats
    n = prof.n_nodes
    T = int(round(prof.duration / tick))

    pev, ev = [], []                      # power events, protocol events
    energy_tl = [[0.0, i, HIGH] for i in range(n)]
    regime_tl = [[0.0, "Good"]]
    site_tl = [[0.0, 1, 0, (1 << n) - 1]]

    def log(lst, sev, text):
        if len(lst) < MAX_EVENTS:
            lst.append([round(sim.now, 3), sev, text])

    # ---- power ----------------------------------------------------------
    def on_power(kind, node, old, new):
        if kind == "utility":
            return
        if kind == "regime":
            regime_tl.append([round(sim.now, 3), new])
            log(pev, "power" if new == "Bad" else "info",
                "Site bus dead: no utility, no generator" if new == "Bad" else "Site bus live again")
            return
        energy_tl.append([round(sim.now, 3), node, new])
        nm = _name(node)
        if new == LOW and old == HIGH:
            log(pev, "power", f"{nm} lost feed, running on rack UPS")
        elif new == OFF:
            log(pev, "bad", f"{nm} UPS exhausted, node is dark")
            if all(e == OFF for e in power.energy):
                log(pev, "bad", "Full blackout: every node is dark")
        elif new == LOW and old == OFF:
            log(pev, "info", f"{nm} booted (on battery until feed settles)")
        elif new == HIGH:
            log(pev, "info", f"{nm} back on mains feed")

    power.listeners.append(on_power)
    orig_reconcile = power._reconcile
    last_site = [(True, False, tuple([True] * n)), stats.gen_failures]

    def reconcile():
        cur = (power.utility_up, power.gen_running, tuple(power.pdu_ok))
        (pu, pg, pp), pgf = last_site
        if cur != (pu, pg, pp) or stats.gen_failures != pgf:
            if pu and not cur[0]:
                log(pev, "power", "Utility outage")
            if stats.gen_failures != pgf:
                log(pev, "bad", "Generator failed to start")
            if cur[1] and not pg:
                log(pev, "info", "Generator running")
            if cur[0] and not pu:
                log(pev, "info", "Utility restored")
            for r in range(n):
                if pp[r] and not cur[2][r]:
                    log(pev, "power", f"PDU {r + 1} tripped ({_name(r)} loses feed)")
                elif cur[2][r] and not pp[r]:
                    log(pev, "info", f"PDU {r + 1} reset")
            mask = sum(1 << r for r in range(n) if cur[2][r])
            site_tl.append([round(sim.now, 3), int(cur[0]), int(cur[1]), mask])
            last_site[:] = [cur, stats.gen_failures]
        orig_reconcile()

    power._reconcile = reconcile

    # ---- protocol -------------------------------------------------------
    if proto == "synod":
        group = SynodGroup(cluster, record=traces)   # recording is slow; no RNG use
    elif proto == "synod-leader":
        group = SynodLeaderGroup(cluster, record=traces)
    elif proto == "paxos":
        group = PaxosGroup(cluster)
    else:
        group = RaftGroup(cluster)
    m = group.m
    nodes = group.nodes
    step_times = {}
    if traces:                            # timestamp every recorded spec state
        rec, o_app = group.rec, group.rec._append
        seen = {}

        def app(slot):
            # The projected state is a pure function of these inputs; skip the
            # (expensive) projection when none changed, since it would dedupe.
            fp = (tuple(nd.votes.get(slot) for nd in nodes), tuple(nd.st.disk.get(slot) for nd in nodes),
                  tuple(nd.true_vote.get(slot) for nd in nodes), slot in group.decided,
                  tuple(power.energy), power.regime)
            if seen.get(slot) == fp:
                return
            seen[slot] = fp
            k = len(rec.traces[slot])
            o_app(slot)
            if len(rec.traces[slot]) > k:
                step_times.setdefault(slot, []).append(round(sim.now, 4))
        rec._append = app

    bucket = {"commits": 0, "lat": [], "viol": 0}
    violations = []
    viol_slots = set()

    orig_choose, orig_ack = m.choose, m.ack

    def choose(slot, value):
        had = slot in m.chosen and value in m.chosen[slot]
        orig_choose(slot, value)
        if had:
            return
        vals = m.chosen[slot]
        if value != NOOP and value not in m.issued:
            bucket["viol"] += 1
            violations.append([round(sim.now, 3), slot, "validity", [str(value)]])
            if len(violations) <= MAX_VIOLATION_EVENTS:
                log(ev, "bad", f"Validity broken at slot {slot}: chose {value!r}, which no client sent")
        if len(vals) > 1 and slot not in viol_slots:
            viol_slots.add(slot)
            bucket["viol"] += 1
            violations.append([round(sim.now, 3), slot, "agreement", [str(v) for v in vals]])
            if len(violations) <= MAX_VIOLATION_EVENTS:
                log(ev, "bad", f"Agreement broken at slot {slot}: both {' and '.join(map(str, vals))} chosen")
            elif len(violations) == MAX_VIOLATION_EVENTS + 1:
                log(ev, "bad", "More violations follow (see the chart)")

    def ack(cmd, delay=0.0):
        new = cmd in m.issued and cmd not in m.committed
        orig_ack(cmd, delay)
        if new:
            bucket["commits"] += 1
            bucket["lat"].append(sim.now + delay - m.issued[cmd])

    m.choose, m.ack = choose, ack

    dirty = [set() for _ in nodes]
    pre_crash = [0] * n
    for node in nodes:
        _wrap_storage(node, dirty[node.id], cluster, sim, ev, log, proto)
        _wrap_lifecycle(node, proto, pre_crash, ev, log)

    # ---- sampling --------------------------------------------------------
    S = {k: [] for k in ("commits", "p50", "pmax", "pending", "msgs", "fsyncs", "viol")}
    S["roles"] = []
    S["mem"], S["disk"], S["dirty"], S["battery"] = [], [], [], []
    last = {"msgs": 0, "fsyncs": 0}
    leaders = [None]

    def sample():
        lat = bucket["lat"]
        S["commits"].append(bucket["commits"])
        S["p50"].append(round(1000 * statistics.median(lat), 3) if lat else None)
        S["pmax"].append(round(1000 * max(lat), 3) if lat else None)
        S["pending"].append(m.pending())
        S["msgs"].append(stats.msgs - last["msgs"])
        S["fsyncs"].append(stats.fsyncs - last["fsyncs"])
        S["viol"].append(bucket["viol"])
        last["msgs"], last["fsyncs"] = stats.msgs, stats.fsyncs
        bucket["commits"], bucket["lat"], bucket["viol"] = 0, [], 0
        S["roles"].append("".join(_role(proto, nd, power) for nd in nodes))
        S["mem"].append([len(nd.st.mem) for nd in nodes])
        S["disk"].append([len(nd.st.disk) for nd in nodes])
        S["dirty"].append([len(d) for d in dirty])
        S["battery"].append([round(100 * power.battery(i) / power.cap[i]) for i in range(n)])
        if len(S["commits"]) < T:
            sim.at(tick, sample)

    def watch_roles():
        lead = tuple(nd.id for nd in nodes if _role(proto, nd, power) == "l")
        if lead != leaders[0]:
            if lead:
                nd = nodes[lead[0]]
                extra = (f" (term {nd.term})" if proto == "raft" else
                         f" (epoch {nd.epoch[0]:.1f}s)" if proto == "synod-leader" else
                         f" (ballot {nd.ballot[0]}.{nd.ballot[1] + 1})")
                log(ev, "info", f"{_name(lead[0])} became leader{extra}")
            elif leaders[0]:
                log(ev, "warn", "No leader")
            leaders[0] = lead
        sim.at(0.05, watch_roles)

    sim.at(tick, sample)
    if proto != "synod":
        sim.at(0.05, watch_roles)

    sim.run(prof.duration)

    # ---- end-of-run metrics (same definitions as run.py) ----------------
    committed = len(m.committed)
    buckets = int(prof.duration // 5)
    live = {int(t // 5) for t in m.commit_times}
    lat = m.latencies()
    metrics = {
        "issued": len(m.issued), "committed": committed,
        "agreement_violations": len(m.agreement_violations()),
        "validity_violations": len(m.validity_violations()),
        "availability": len(live) / buckets,
        "lat_p50_ms": 1000 * pct(lat, 0.5), "lat_p99_ms": 1000 * pct(lat, 0.99),
        "degraded_p99_ms": 1000 * pct(m.latencies(up=n // 2 + 1), 0.99),
        "pending_at_end": m.pending(),
        "fsync_per_commit": stats.fsyncs / max(1, committed),
        "msgs_per_commit": stats.msgs / max(1, committed),
        "energy_mj_per_commit": (stats.fsyncs * prof.e_fsync_mj + stats.msgs * prof.e_msg_mj) / max(1, committed),
        **group.summary(),
        **service_metrics(m, prof, stats),
        **{f"dc_{k}": v for k, v in asdict(stats).items() if k not in ("msgs", "fsyncs")},
    }
    metrics = {k: (None if isinstance(v, float) and v != v else v) for k, v in metrics.items()}

    out = {
        "protocol": proto,
        "metrics": metrics,
        "series": S,
        "events": ev,
        "violations": violations[:2000],
        "unit": _unit(proto),
    }
    if traces:
        out["_traces"] = (group.rec, step_times)
    if with_power:
        out["_power"] = {
            "regime": regime_tl, "energy": energy_tl, "site": site_tl, "events": pev,
            "battery": S["battery"],
            "capacity_s": [round(c, 1) for c in power.cap],
        }
    return out


def _wrap_storage(node, dirty, cluster, sim, ev, log, proto):
    st, stats, policy = node.st, cluster.stats, cluster.policy
    nm = _name(node.id)
    o_put, o_many, o_del, o_flush, o_off, o_persist = (
        st.put, st.put_many, st.delete, st.flush, st.on_off, st._persist)

    def put(key, value):
        if policy != "sync":
            dirty.add(key)
        return o_put(key, value)

    def put_many(items):
        if policy != "sync":
            dirty.update(k for k, _ in items)
        return o_many(items)

    def delete(key):
        if policy != "sync":
            dirty.add(key)
        return o_del(key)

    def flush(atomic=False):
        r = o_flush(atomic)
        dirty.clear()
        return r

    def on_off():
        fails = stats.plp_failures
        o_off()
        if policy in ("plp", "plp-lossy"):
            if stats.plp_failures > fails:
                log(ev, "bad", f"{nm} final save on battery-out FAILED: {len(dirty)} unsaved writes gone")
            else:
                log(ev, "good", f"{nm} final save on battery-out landed")
        elif dirty:
            log(ev, "warn", f"{nm} went dark with {len(dirty)} writes still in page cache, now lost")
        dirty.clear()

    def persist(key, value, atomic=False):
        before = stats.torn_detected + stats.torn_silent
        silent = stats.torn_silent
        o_persist(key, value, atomic)
        if stats.torn_detected + stats.torn_silent > before:
            what = f"record {key[1] if isinstance(key, tuple) else key}"
            if stats.torn_silent > silent:
                log(ev, "bad", f"{nm} torn write on battery, {what}: garbage on disk, no checksum to catch it")
            else:
                log(ev, "warn", f"{nm} torn write on battery, {what}: checksum will reject it on boot")

    st.put, st.put_many, st.delete, st.flush, st.on_off, st._persist = (
        put, put_many, delete, flush, on_off, persist)


def _wrap_lifecycle(node, proto, pre_crash, ev, log):
    nm = _name(node.id)
    o_crash, o_boot = node.on_crash, node.on_boot

    def on_crash():
        pre_crash[node.id] = _size(proto, node)
        o_crash()

    def on_boot(disk):
        o_boot(disk)
        before, after = pre_crash[node.id], _size(proto, node)
        lost = before - after
        unit = _unit(proto)
        if lost > 0:
            why = " (log cut at first missing/torn record)" if proto == "raft" else ""
            log(ev, "warn", f"{nm} rebooted with {after:,} of {before:,} {unit}; forgot {lost:,}{why}")
        else:
            log(ev, "info", f"{nm} rebooted with all {after:,} {unit}")

    node.on_crash, node.on_boot = on_crash, on_boot


def scenario(profile, policy, seed=1, duration=None, tick=1.0, runner=None):
    """Record every protocol under one power schedule."""
    args = [(p, policy, profile, seed, duration, tick, p in SYNODS) for p in PROTOCOLS]
    runs = list(runner(_job, args)) if runner else [_job(a) for a in args]
    prof = PROFILES[profile]
    out = {
        "scenario": {
            "profile": profile, "policy": policy, "seed": seed,
            "duration": float(duration or prof.duration), "tick": tick,
            "params": profile_params(prof.with_(duration=float(duration or prof.duration))),
            "policy_text": POLICY_TEXT[policy],
        },
        "power": runs[0].pop("_power"),
        "protocols": {r["protocol"]: r for r in runs},
    }
    return out


# Default durability settings of systems in production today, mapped onto the
# simulator's protocols and storage policies. "periodic" = the simulator's
# 'volatile' policy with its background sync period set to the system's
# default fsync interval. These model the published defaults; they are not
# runs of the real software.
SYSTEMS = [
    {"id": "etcd", "name": "etcd (Kubernetes)", "proto": "raft", "policy": "sync", "overrides": {},
     "persists": "fsync of the WAL before every acknowledged write",
     "src": "https://etcd.io/docs/v3.5/metrics/", "src_label": "etcd metrics docs (wal_fsync)"},
    {"id": "consul", "name": "Consul", "proto": "raft", "policy": "sync", "overrides": {},
     "persists": "fsync of every Raft log entry before the leader acks",
     "src": "https://developer.hashicorp.com/consul/docs/deploy/server/wal", "src_label": "Consul WAL LogStore docs"},
    {"id": "zookeeper", "name": "ZooKeeper", "proto": "paxos", "policy": "sync", "overrides": {},
     "persists": "forceSync=yes: txn log fsynced before a proposal is acked",
     "model_note": "Zab is a leader-based atomic broadcast; modelled with the Multi-Paxos implementation.",
     "src": "https://www.netdata.cloud/guides/zookeeper/zookeeper-fsync-warning-adversely-affect-latency/", "src_label": "ZooKeeper forceSync"},
    {"id": "yugabyte", "name": "YugabyteDB", "proto": "raft", "policy": "volatile", "overrides": {"writeback": 1.0},
     "persists": "durable_wal_write=false: WAL synced every 1 s (or 1 MB)",
     "src": "https://docs.yugabyte.com/stable/reference/configuration/yb-tserver/", "src_label": "yb-tserver flags"},
    {"id": "kafka", "name": "Kafka (acks=all)", "proto": "raft", "policy": "volatile", "overrides": {"writeback": 30.0},
     "persists": "log.flush.interval.messages=Long.MAX: no fsync, OS writeback (Linux default ~30 s)",
     "model_note": "Kafka replicates with ISR, not Raft; modelled with the Raft implementation (leader + log).",
     "src": "https://kafka-options-explorer.conduktor.io/config/log-flush-interval-messages/", "src_label": "Kafka flush config"},
    {"id": "nats", "name": "NATS JetStream", "proto": "raft", "policy": "volatile", "overrides": {"writeback": 120.0},
     "persists": "sync_interval default: data fsynced every 2 min",
     "src": "https://jepsen.io/analyses/nats-2.12.1", "src_label": "Jepsen: NATS 2.12.1"},
    {"id": "synod-plp", "name": "SynodEnergy (your spec)", "proto": "synod", "policy": "plp", "overrides": {},
     "persists": "no fsync on the hot path; flush at Low, atomic save at Low→Off",
     "src": "", "src_label": "spec0/SynodEnergySpec.tla"},
    {"id": "synod-leader-plp", "name": "SynodEnergy + leader", "proto": "synod-leader", "policy": "plp", "overrides": {},
     "persists": "same as your spec; one leader proposes, so no split votes",
     "src": "", "src_label": "protocols/synod_leader.py"},
    {"id": "paxos-plp", "name": "Multi-Paxos + your spec's persistence", "proto": "paxos", "policy": "plp", "overrides": {},
     "persists": "same energy-aware persistence as your spec, with a Paxos leader",
     "src": "", "src_label": "this simulator"},
]

SYSTEM_METRICS = ("agreement_violations", "validity_violations", "availability", "lat_p50_ms",
                  "lat_p99_ms", "degraded_p99_ms", "fsync_per_commit", "energy_mj_per_commit",
                  "issued", "committed", "dc_plp_failures", "acked_lost", "duplicate_commits",
                  "quorum_availability", "protocol_stall_min_per_day", "recovery_p50_s",
                  "grid_ride_through", "writes_lost_at_power_off", "disk_kib_per_commit")


def _system_job(a):
    sysid, profile, seed, duration = a
    s = next(x for x in SYSTEMS if x["id"] == sysid)
    r = record(s["proto"], s["policy"], profile, seed, duration, with_power=False, overrides=s["overrides"])
    m = {k: r["metrics"].get(k) for k in SYSTEM_METRICS}
    m["first_violation_t"] = r["violations"][0][0] if r["violations"] else None
    return sysid, m


def systems(profile, seed=1, duration=None, runner=None):
    """Run every SYSTEMS preset on one site and seed (same power schedule)."""
    args = [(s["id"], profile, seed, duration) for s in SYSTEMS]
    res = dict(runner(_system_job, args) if runner else map(_system_job, args))
    return {"profile": profile, "seed": seed,
            "systems": [{**{k: v for k, v in s.items() if k != "overrides"},
                         "sync_period_s": s["overrides"].get("writeback"), "metrics": res[s["id"]]}
                        for s in SYSTEMS]}


def _job(a):
    r = record(*a)
    r.pop("_traces", None)
    return r


if __name__ == "__main__":
    import json
    import time
    t0 = time.time()
    s = scenario("edge-torn", "sync", 1)
    print(round(time.time() - t0, 1), "s", len(json.dumps(s)) // 1024, "KB")
    for p, r in s["protocols"].items():
        print(p, {k: r["metrics"][k] for k in ("committed", "agreement_violations", "lat_p50_ms")}, len(r["events"]))
    assert POLICIES
