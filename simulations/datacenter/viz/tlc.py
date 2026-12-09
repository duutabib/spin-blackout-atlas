"""Check a recorded Synod run against spec0/SynodEnergySpec.tla with TLC.

Same mechanism as run.py --trace (tlc_hook.write_module/run_tlc), plus the
simulated time of every recorded step, so the viewer can jump to the exact
moment a run stops being a behavior of the spec.
"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tlc_hook import FIELDS, JAR, explain_divergence, run_tlc, write_module  # noqa: E402

from record import record  # noqa: E402

WORK = Path(__file__).parent / ".tlc-work"


def available():
    return JAR.exists() and shutil.which("java") is not None


def check(profile, policy, seed=1, duration=None, proto="synod"):
    r = record(proto, policy, profile, seed, duration, with_power=False, traces=True)
    rec, times = r["_traces"]
    items = [(s, tr, times[s]) for s, tr in rec.traces.items() if len(tr) > 1]
    traces = [tr for _, tr, _ in items]
    WORK.mkdir(exist_ok=True)
    d = Path(tempfile.mkdtemp(dir=WORK))
    try:
        write_module(traces, d)
        res = run_tlc(d)
        log = (d / "tlc.log").read_text().splitlines()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    res.pop("log", None)
    res["log_tail"] = "\n".join(log[-60:])
    res.update(protocol=proto, profile=profile, policy=policy, seed=seed, traces=len(traces),
               steps=sum(len(t) - 1 for t in traces), fields=FIELDS,
               sim_agreement_violations=r["metrics"]["agreement_violations"],
               slots=[[s, tm[0], tm[-1]] for s, _, tm in items])
    t, i = res.get("trace"), res.get("step")
    if t and i:
        slot, tr, tm = items[t - 1]
        if res["verdict"] == "non-conforming step":
            a, b = i - 1, i                  # no spec action leads from state i to i+1
            res["divergence"] = explain_divergence(traces, t, i)
        else:
            a, b = max(0, i - 2), i - 1      # state i breaks the invariant
        res.update(slot=slot, time=tm[b], before=tr[a], after=tr[b],
                   prefix=[[tm[k], tr[k]] for k in range(max(0, b - 6), b + 1)])
    return res


if __name__ == "__main__":
    import json
    r = check("edge", "sync", 1)
    r.pop("log_tail")
    print(json.dumps({k: v for k, v in r.items() if k not in ("slots", "prefix")}, indent=1))
