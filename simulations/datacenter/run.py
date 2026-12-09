"""Run the datacenter experiment matrix: protocol x persistence policy x site profile.

    python run.py                       # full matrix, 10 seeds, writes results/
    python run.py --seeds 3 --quick     # 15-minute runs for a fast look
    python run.py --one synod plp edge  # single run, prints its metrics
    python run.py --trace               # also hook Synod runs into TLC
"""
import argparse
import csv
import json
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from datacenter import POLICIES, PROFILES, build  # noqa: E402
from engine import Sim  # noqa: E402
from protocols.common import service_metrics  # noqa: E402
from protocols.paxos import PaxosGroup  # noqa: E402
from protocols.raft import RaftGroup  # noqa: E402
from protocols.synod import SynodGroup  # noqa: E402
from protocols.synod_leader import SynodLeaderGroup  # noqa: E402

PROTOCOLS = {"synod": SynodGroup, "synod-leader": SynodLeaderGroup, "paxos": PaxosGroup, "raft": RaftGroup}
SYNODS = ("synod", "synod-leader")       # runs that TLC can check against the spec
RESULTS = Path(__file__).parent / "results"


def pct(xs, q):
    if not xs:
        return float("nan")
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def simulate(proto, policy, profile, seed, duration=None, keep_traces=False):
    prof = PROFILES[profile]
    if duration:
        prof = prof.with_(duration=duration)
    sim = Sim(seed)
    cluster = build(sim, prof, policy)
    group = PROTOCOLS[proto](cluster, record=True) if keep_traces else PROTOCOLS[proto](cluster)
    t0 = time.time()
    sim.run(prof.duration)
    m, st = group.m, cluster.stats

    committed = len(m.committed)
    buckets = int(prof.duration // 5)
    live = {int(t // 5) for t in m.commit_times}
    lat = m.latencies()
    agree = m.agreement_violations()
    row = {
        "protocol": proto, "policy": policy, "profile": profile, "seed": seed,
        "issued": len(m.issued), "committed": committed,
        "agreement_violations": len(agree),
        "validity_violations": len(m.validity_violations()),
        "availability": len(live) / buckets,
        "lat_p50_ms": 1000 * pct(lat, 0.5), "lat_p99_ms": 1000 * pct(lat, 0.99),
        # issued while exactly a bare quorum of nodes was powered
        "degraded_p99_ms": 1000 * pct(m.latencies(up=prof.n_nodes // 2 + 1), 0.99),
        "pending_at_end": m.pending(),
        "fsync_per_commit": st.fsyncs / max(1, committed),
        "msgs_per_commit": st.msgs / max(1, committed),
        "energy_mj_per_commit": (st.fsyncs * prof.e_fsync_mj + st.msgs * prof.e_msg_mj) / max(1, committed),
        **group.summary(),
        **service_metrics(m, prof, st),
        **{f"dc_{k}": v for k, v in asdict(st).items() if k not in ("msgs", "fsyncs")},
        "wall_s": round(time.time() - t0, 2),
    }
    if agree:
        s = agree[0]
        row["first_violation"] = f"slot {s}: {list(m.chosen[s])}"
    if keep_traces and proto in SYNODS:
        return row, [tr for tr in group.rec.traces.values() if len(tr) > 1]
    return row


def _job(args):
    return simulate(*args)


def _median(xs):
    xs = [x for x in xs if x == x]          # drop NaN (no samples in that run)
    return statistics.median(xs) if xs else float("nan")


def aggregate(rows):
    groups = {}
    for r in rows:
        groups.setdefault((r["profile"], r["protocol"], r["policy"]), []).append(r)
    out = []
    for (prof, proto, pol), rs in sorted(groups.items()):
        mean = lambda k: statistics.fmean(r[k] for r in rs)  # noqa: E731
        out.append({
            "profile": prof, "protocol": proto, "policy": pol, "runs": len(rs),
            "runs_unsafe": sum(1 for r in rs if r["agreement_violations"] or r["validity_violations"]),
            "agreement_viol_slots": sum(r["agreement_violations"] for r in rs),
            "validity_viol_slots": sum(r["validity_violations"] for r in rs),
            "availability": mean("availability"),
            "goodput_per_s": statistics.fmean(r["committed"] for r in rs) / PROFILES[prof].duration,
            "lat_p50_ms": _median(r["lat_p50_ms"] for r in rs),
            "lat_p99_ms": _median(r["lat_p99_ms"] for r in rs),
            "fsync_per_commit": mean("fsync_per_commit"),
            "msgs_per_commit": mean("msgs_per_commit"),
            "energy_mj_per_commit": mean("energy_mj_per_commit"),
            "degraded_p99_ms": _median(r["degraded_p99_ms"] for r in rs),
            "pending_at_end": mean("pending_at_end"),
            "blackouts": mean("dc_full_blackouts"),
            "acked_lost": mean("acked_lost"),
            "duplicate_commits": mean("duplicate_commits"),
            "quorum_availability": _median(r["quorum_availability"] or float("nan") for r in rs),
            "protocol_stall_min_per_day": mean("protocol_stall_min_per_day"),
            "recovery_p50_s": _median(r["recovery_p50_s"] if r["recovery_p50_s"] is not None else float("nan") for r in rs),
            "grid_ride_through": _median(r["grid_ride_through"] if r["grid_ride_through"] is not None else float("nan") for r in rs),
            "writes_lost_at_power_off": mean("writes_lost_at_power_off"),
            "final_save_max_records": max(r["final_save_max_records"] for r in rs),
            "disk_kib_per_commit": mean("disk_kib_per_commit"),
        })
    return out


def trace_check(profile, policy, seed, duration, proto="synod"):
    from tlc_hook import explain_divergence, run_tlc, write_module
    row, traces = simulate(proto, policy, profile, seed, duration, keep_traces=True)
    d = RESULTS / "tlc" / f"{proto}-{profile}-{policy}-s{seed}"
    write_module(traces, d)
    res = run_tlc(d)
    res.update(protocol=proto, profile=profile, policy=policy, seed=seed, traces=len(traces),
               steps=sum(len(t) - 1 for t in traces),
               sim_agreement_violations=row["agreement_violations"])
    if res.get("trace") and res["verdict"] == "non-conforming step":
        res["divergence"] = explain_divergence(traces, res["trace"], res["step"])
    return res


def _write_summary(rows):
    agg = aggregate(rows)
    with open(RESULTS / "summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(agg[0]))
        w.writeheader()
        w.writerows(agg)
    for r in agg:
        print("{profile:11} {protocol:12} {policy:9} unsafe {runs_unsafe:2}/{runs} "
              "avail {availability:.3f} p50 {lat_p50_ms:6.2f}ms "
              "fsync/c {fsync_per_commit:5.2f} mJ/c {energy_mj_per_commit:6.2f} "
              "deg-p99 {degraded_p99_ms:9.1f}ms".format(**r))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--quick", action="store_true", help="15-minute simulated runs")
    ap.add_argument("--one", nargs=3, metavar=("PROTO", "POLICY", "PROFILE"))
    ap.add_argument("--trace", action="store_true", help="TLC-check Synod traces")
    ap.add_argument("--no-matrix", action="store_true")
    ap.add_argument("--resummarize", action="store_true", help="rebuild summary.csv from runs.csv")
    a = ap.parse_args()
    duration = 900.0 if a.quick else None
    RESULTS.mkdir(exist_ok=True)

    if a.resummarize:
        rows = []
        for r in csv.DictReader(open(RESULTS / "runs.csv")):
            for k, v in r.items():
                try:
                    r[k] = float(v) if "." in v or v == "nan" else int(v)
                except ValueError:
                    pass
            rows.append(r)
        _write_summary(rows)
        return

    if a.one:
        print(json.dumps(simulate(*a.one, seed=1, duration=duration), indent=2))
        return

    if not a.no_matrix:
        jobs = [(p, pol, prof, s, duration) for prof in PROFILES for p in PROTOCOLS
                for pol in POLICIES for s in range(a.seeds)]
        t0 = time.time()
        with ProcessPoolExecutor(a.jobs) as ex:
            rows = list(ex.map(_job, jobs))
        print(f"{len(rows)} runs in {time.time() - t0:.0f}s")
        keys = sorted({k for r in rows for k in r}, key=lambda k: list(rows[0]).index(k) if k in rows[0] else 99)
        with open(RESULTS / "runs.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(rows)
        _write_summary(rows)

    if a.trace:
        out = []
        for proto in SYNODS:
            for prof in PROFILES:
                for pol in POLICIES:
                    r = trace_check(prof, pol, seed=1, duration=duration, proto=proto)
                    print(json.dumps(r))
                    out.append(r)
        (RESULTS / "tlc_conformance.json").write_text(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
