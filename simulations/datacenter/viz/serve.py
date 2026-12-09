"""Local web viewer: runs the datacenter simulation and TLC on demand.

    python3 viz/serve.py            # then open http://127.0.0.1:8765
    python3 viz/serve.py --port 9000

Endpoints
    GET /                 the viewer (index.html)
    GET /api/meta         site profiles, policies, batch results, TLC availability
    GET /api/run?profile=edge&policy=plp&seed=1&duration=3600
                          all three protocols under one power schedule
    GET /api/systems?profile=edge&seed=1&duration=3600
                          default durability settings of live systems on the same site
    GET /api/tlc?profile=edge&policy=plp&seed=1&duration=3600
                          replay the Synod run's sampled slots through TLC
"""
import argparse
import csv
import json
import sys
import threading
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import record  # noqa: E402
import tlc  # noqa: E402
from record import POLICIES, POLICY_TEXT, PROFILES, profile_params  # noqa: E402

RESULTS = HERE.parent / "results"
HEAD = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        '</head><body>')


def meta():
    summary = []
    if (RESULTS / "summary.csv").exists():
        for r in csv.DictReader(open(RESULTS / "summary.csv")):
            summary.append({k: _num(v) for k, v in r.items()})
    batch_tlc = []
    if (RESULTS / "tlc_conformance.json").exists():
        for r in json.loads((RESULTS / "tlc_conformance.json").read_text()):
            batch_tlc.append({k: v for k, v in r.items() if k not in ("command", "log")})
    return {
        "profiles": {k: profile_params(p) for k, p in PROFILES.items()},
        "policies": {p: POLICY_TEXT[p] for p in POLICIES},
        "summary": summary,
        "batch_tlc": batch_tlc,
        "tlc_available": tlc.available(),
        "mode": "live",
    }


def _num(v):
    try:
        return int(v)
    except ValueError:
        try:
            f = float(v)
            return None if f != f else f
        except ValueError:
            return v


class Cache:
    def __init__(self, size=16):
        self.size, self.d, self.lock = size, OrderedDict(), threading.Lock()
        self.inflight = {}

    def get(self, key, make):
        with self.lock:
            if key in self.d:
                self.d.move_to_end(key)
                return self.d[key]
            ev = self.inflight.get(key)
            if ev is None:
                ev = self.inflight[key] = threading.Event()
                owner = True
            else:
                owner = False
        if not owner:
            ev.wait()
            with self.lock:
                return self.d.get(key) or make()
        try:
            val = make()
            with self.lock:
                self.d[key] = val
                while len(self.d) > self.size:
                    self.d.popitem(last=False)
            return val
        finally:
            with self.lock:
                self.inflight.pop(key).set()


POOL = None
RUNS, CHECKS, SYSTEMS = Cache(16), Cache(32), Cache(16)


def _params(q):
    profile = q.get("profile", ["edge"])[0]
    policy = q.get("policy", ["plp"])[0]
    if profile not in PROFILES or policy not in POLICIES:
        raise ValueError(f"unknown profile/policy: {profile}/{policy}")
    seed = int(q.get("seed", ["1"])[0])
    duration = float(q.get("duration", [PROFILES[profile].duration])[0])
    if not 60 <= duration <= 4 * 3600:
        raise ValueError("duration must be between 60 and 14400 simulated seconds")
    return profile, policy, seed, duration


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("  %s\n" % (fmt % args))

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                self._send(200, HEAD + (HERE / "index.html").read_text() + "</body></html>",
                           "text/html; charset=utf-8")
            elif u.path == "/api/meta":
                self._send(200, json.dumps(meta()))
            elif u.path == "/api/run":
                p = _params(q)
                tick = 1.0 if p[3] <= 3600 else 2.0
                body = RUNS.get(p, lambda: json.dumps(
                    record.scenario(*p, tick=tick, runner=POOL.map), separators=(",", ":")))
                self._send(200, body)
            elif u.path == "/api/systems":
                p = _params(q)
                body = SYSTEMS.get((p[0], p[2], p[3]), lambda: json.dumps(
                    record.systems(p[0], p[2], p[3], runner=POOL.map)))
                self._send(200, body)
            elif u.path == "/api/tlc":
                p = _params(q)
                if not tlc.available():
                    self._send(503, json.dumps({"error": "Java or tla2tools.jar not found"}))
                    return
                body = CHECKS.get(p, lambda: json.dumps(tlc.check(*p)))
                self._send(200, body)
            else:
                self._send(404, json.dumps({"error": "not found"}))
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}))
        except Exception as e:  # surface the failure to the page
            self._send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}))


def main():
    global POOL
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    POOL = ProcessPoolExecutor(4)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Blackout Bench on http://{a.host}:{a.port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        POOL.shutdown(cancel_futures=True)


if __name__ == "__main__":
    main()
