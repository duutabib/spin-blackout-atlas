"""Bundle every (site, storage) scenario for seed 1 into one self-contained page.

    python3 viz/export.py           # writes viz/dist/blackout-bench.html

The page is the same index.html the local server uses; the recorded runs
and TLC verdicts ride along as gzip+base64 JSON, so it works without the
simulator (seed and length are then fixed to the recorded ones).
"""
import base64
import gzip
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import record  # noqa: E402
import serve  # noqa: E402
import tlc  # noqa: E402

SEED, TICK = 1, 1.0


def _scenario(key):
    prof, pol = key
    return key, record.scenario(prof, pol, SEED, tick=TICK)


def _systems(prof):
    return prof, record.systems(prof, SEED)


def _tlc(key):
    return key, tlc.check(*key, SEED)


def main():
    keys = [(p, q) for p in record.PROFILES for q in record.POLICIES]
    with ProcessPoolExecutor(8) as ex:
        scen = dict(ex.map(_scenario, keys))
        checks = dict(ex.map(_tlc, keys)) if tlc.available() else {}
        systems = dict(ex.map(_systems, list(record.PROFILES)))
    meta = serve.meta()
    meta.update(mode="static", tlc_available=False)
    bundle = {
        "meta": meta,
        "default": {"profile": "edge-torn", "policy": "sync"},
        "scenarios": {f"{p}|{q}": v for (p, q), v in scen.items()},
        "tlc": {f"{p}|{q}": v for (p, q), v in checks.items()},
        "systems": systems,
    }
    raw = json.dumps(bundle, separators=(",", ":")).encode()
    b64 = base64.b64encode(gzip.compress(raw, 9)).decode()
    page = (HERE / "index.html").read_text()
    tag = '<script id="bundle" type="text/plain"></script>'
    assert tag in page
    out = HERE / "dist" / "blackout-bench.html"
    out.parent.mkdir(exist_ok=True)
    out.write_text(page.replace(tag, f'<script id="bundle" type="text/plain">{b64}</script>'))
    print(f"{out}  raw {len(raw) / 1e6:.1f} MB -> page {out.stat().st_size / 1e6:.1f} MB")
    for (p, q), r in checks.items():
        print(f"  {p:11} {q:9} {r['verdict']}")


if __name__ == "__main__":
    main()
