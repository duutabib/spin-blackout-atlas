# Datacenter simulation for SynodEnergy vs Paxos vs Raft

A discrete-event datacenter (grid, generator, rack UPS/PDU, network, disks) that runs
four consensus protocols under the same power-failure schedule:

* **synod**: `spec0/SynodEnergySpec.tla` executed as written: every sim step is one spec action.
* **synod-leader**: the same spec actions with a heartbeat-elected leader as the only proposer
  (`protocols/synod_leader.py`). Each slot gets one value, so any two live nodes decide it. The
  leader only restricts which `Vote(n, v)` steps happen, so its runs are still spec behaviors.
* **paxos**: Multi-Paxos with a stable leader.
* **raft**: Raft (election and log replication).

Each protocol is crossed with four **persistence policies**. Both Synod variants are also hooked into
TLC, which checks that the simulated behavior is a behavior of the spec.

Python 3.10+, standard library only. TLC comes from the Toolbox bundled in this repo.

```sh
cd simulations/datacenter
python3 run.py --seeds 10 --trace      # full matrix (480 runs, ~2 min) + 16 TLC checks (~6 min)
python3 run.py --quick --seeds 3       # 15-minute simulated runs
python3 run.py --one raft volatile edge
python3 run.py --resummarize           # rebuild results/summary.csv from results/runs.csv
```

Outputs: `results/runs.csv` (one row per run), `results/summary.csv` (aggregated),
`results/tlc_conformance.json`, and `results/tlc/<profile>-<policy>-s1/` (generated
`TraceSynodEnergy.tla` + `tlc.log`).

---

## 1. The datacenter

```
utility grid ──┐
               ├─ site bus ──┬─ PDU 0 ── UPS 0 ── n1
generator ─────┘             ├─ PDU 1 ── UPS 1 ── n2
                             └─ PDU 2 ── UPS 2 ── n3       (one node per rack = failure domain)
```

| profile | what it stands for | power events (compressed time) | disk |
|---|---|---|---|
| `hyperscale` | Tier-III-style site | utility outage every ~15 min, generator starts in 12 s and fails to start 10% of the time, 4-min UPS, PDU trips | 2 ms fsync |
| `edge` | micro-DC / telco cabinet | outage every ~4 min, no generator, 30–90 s degraded batteries | 8 ms fsync |
| `edge-torn` | edge + spec's `FlushCorrupt` | each write issued on battery tears with p=1%, **checksummed** (detected, dropped) | |
| `edge-silent` | edge + spec's `FlushSilentCorrupt` | same, **no checksum** (reads back as a plausible wrong value) | |

Failure rates are deliberately far above real sites so that a one-hour run sees many
outages. Read the numbers as relative comparisons, not as SLO predictions.

### Persistence policies (`datacenter.Storage`)

| policy | meaning | real-world analogue |
|---|---|---|
| `sync` | write + fsync before any reply that depends on it | what Raft/Paxos papers assume |
| `volatile` | page cache, writeback every 5 s; power loss drops the rest | `--unsafe-no-fsync`, or disks that lie about flushes |
| `plp` | **the spec's design**: no fsync on the hot path; voluntary `Flush` on dropping to UPS; **atomic emergency persist at Low→Off** | supercap-backed SSD / NVDIMM / battery-backed cache |
| `plp-lossy` | as `plp`, but the emergency persist lands only 90% of the time | aged supercaps, abrupt cut |

### How the sim maps onto `SynodEnergySpec`

| spec | datacenter |
|---|---|
| `regime = "Good"` | site bus live (utility **or** generator) |
| `energy = High / Low / Off` | fed by PDU / on rack UPS / UPS exhausted |
| `EnergyStep` High→Low, Low→Off | feed lost; battery depleted (Off step does the atomic persist + amnesia) |
| `EnergyUp` Off→Low, Low→High | boot after feed returns (vote := `LastGoodVote`); settle |
| `EnterGood` / `EnterBad` | bus gains / loses its last source (always emitted before the node steps it enables) |
| `Vote(n,v)` | node receives a client proposal for a slot |
| `Decide` | a quorum of live votes exists |
| `Flush` / `FlushCorrupt` / `FlushSilentCorrupt` | voluntary flush on entering Low, torn or not |
| `trueVote` (ghost) | recorded by the sim, never read by the protocol |

Each client command opens a fresh single-decree instance (slot). 15% of slots are contended
by two clients. 20% of losing clients miss the decision and keep re-proposing for 120 s.
The spec's unconstrained `Vote` already allows this; without it, a decided slot is never
voted on again and amnesia stays hidden.

---

## 2. Hooking the datacenter into the spec (TLC trace validation)

`tlc_hook.py` samples about 120–150 slots per run and projects each one onto the spec's
eight variables after every step. It then writes `TraceSynodEnergy.tla`, which does:

```tla
SE == INSTANCE SynodEnergySpec WITH Node <- {"n1","n2","n3"}, Value <- {"v1","v2"}, ...
TNext == i < Len(Traces[t]) /\ i' = i + 1 /\ <vars' = Traces[t][i+1]> /\ SE!Next
```

TLC then checks every recorded transition against `SE!Next`, unmodified, and checks
`TypeOK`, `SafetyInv`, `AgreementInv` and `Validity` on every recorded state. A deadlock
means a datacenter step that is **not** an action of the spec.

Observed with TLC 2.16, seed 1, full one-hour runs:

| policy | verdict (all 4 profiles unless noted) | first divergent step |
|---|---|---|
| `plp` | **conforms**: ~4,600–4,900 steps over 122–150 slots, all invariants hold | n/a |
| `plp-lossy` | conforms on hyperscale/edge/edge-torn; **non-conforming on edge-silent** | `energy[n2]: Low→Off` wiped the vote but `stable` was not written. The PLP failure breaks the spec's atomic-persist assumption. |
| `volatile` | non-conforming | page-cache writeback changes `stable` while the node is at High. The spec only lets `stable` change at Low/Off. |
| `sync` | non-conforming | `Vote` also writes `stable`. The spec's `Vote` leaves `stable` UNCHANGED, so write-through is outside the spec. |

What this does and does not establish: the sampled traces of the `plp` runs are spec
behaviors. That is trace-level evidence, not a proof that the simulator refines the spec.
`plp-lossy` passing on three profiles only means no PLP failure hit a *sampled* slot in
seed 1. Initial states are not checked against `Init`, because slots open mid-run and the
spec's `Init` fixes `regime = "Bad"`.

---

## 3. Results: 10 seeds × 1 h simulated per cell

### Safety: runs (of 10) with an Agreement or Validity violation

| profile | policy | synod | paxos | raft |
|---|---|---:|---:|---:|
| hyperscale | sync | 0 | 0 | 0 |
| | volatile | 1 | 0 | 0 |
| | **plp** | **0** | **0** | **0** |
| | plp-lossy | 0 | 0 | 0 |
| edge | sync | 0 | 0 | 0 |
| | volatile | 5 | 9 | **10** |
| | **plp** | **0** | **0** | **0** |
| | plp-lossy | 2 | 6 | 3 |
| edge-torn | sync | 1 | 1 | **10** |
| | volatile | 8 | 10 | 9 |
| | **plp** | **0** | **0** | **0** |
| | plp-lossy | 3 | 6 | 5 |
| edge-silent | sync | 7 | 8 | 10 |
| | volatile | 8 | 10 | 9 |
| | **plp** | **0** | **0** | **0** |
| | plp-lossy | 9 | 5 | 8 |

Sanity check: under `sync` with no storage faults, all three protocols were safe in every
run, including runs with 4–8 full-site blackouts. The violations come from the storage and
power model, not from bugs in the Paxos/Raft code.

### Cost and liveness (median over seeds)

| profile | protocol | policy | p50 commit | fsync / commit | nominal mJ / commit | p99 while only 2 of 3 nodes up |
|---|---|---|---:|---:|---:|---:|
| hyperscale | raft | sync | 5.55 ms | 2.96 | 17.8 | 7.3 ms |
| hyperscale | paxos | sync | 3.58 ms | 3.51 | 21.2 | 5.3 ms |
| hyperscale | synod | sync | 2.87 ms | 2.98 | 15.8 | **97 s** |
| hyperscale | raft | plp | 1.58 ms | 0.00 | 3.0 | 3.3 ms |
| hyperscale | paxos | plp | 1.58 ms | 0.00 | 3.6 | 3.3 ms |
| hyperscale | synod | plp | **0.87 ms** | 0.00 | **0.9** | **94 s** |
| edge | raft | sync | 23.4 ms | 2.84 | 27.8 | 39 ms |
| edge | paxos | sync | 16.5 ms | 3.40 | 31.7 | 32 ms |
| edge | synod | plp | 4.7 ms | 0.00 | 11.0 | **211 s** |

Availability (share of 5-second windows with a commit) is about 0.998 on hyperscale and
0.60 on edge for every protocol. Edge loss is dominated by full-site blackouts, which no
protocol can mask.

### SynodEnergy + leader (`synod-leader`), same 10 seeds

Unsafe runs (of 10):

| profile | sync | volatile | plp | plp-lossy |
|---|---:|---:|---:|---:|
| hyperscale | 0 | 0 | 0 | 0 |
| edge | 0 | **0** (synod 5, paxos 9, raft 10) | 0 | **0** (2 / 6 / 3) |
| edge-torn | 0 | **0** (8 / 10 / 9) | 0 | **0** (3 / 6 / 5) |
| edge-silent | 1 (7 / 8 / 10) | **0** (8 / 10 / 9) | 0 | **0** (9 / 5 / 8) |

| profile | policy | p50 commit | nominal mJ / commit | availability | p99 while only 2 of 3 up |
|---|---|---:|---:|---:|---:|
| hyperscale | plp | 1.63 ms (synod 0.87, paxos 1.58) | 2.5 (0.9 / 3.6) | 0.998 (synod 0.981) | **3.3 ms** (synod 94 s) |
| hyperscale | sync | 3.64 ms | 17.3 | 0.998 | 5.2 ms |
| edge | plp | 8.9 ms (synod 4.7, paxos 8.5) | 13.5 | 0.613 (synod 0.598) | **25 ms** (synod 211 s) |

TLC: the leader runs conform to `SynodEnergySpec` under `plp` on every site, as the plain
Synod runs do. They leave the spec under `sync`/`volatile`, for the same reasons as before,
and under `plp-lossy` when a final save fails.

What changed:
* **Liveness is fixed.** With one proposer per slot there is never a 1–1 split, so any two
  live nodes decide. The degraded p99 drops from minutes to Paxos's.
* **Safety got better than Paxos and Raft, not just equal.** Every slot has exactly one
  proposed value, so a node that forgot its vote can only re-vote the same value. Amnesia
  stops mattering. Only a value forged by silent corruption can produce a second one,
  which happened in 1 run out of 160. Paxos and Raft lose to amnesia because a new leader
  re-proposes (no-ops, or a truncated log) into slots it believes are empty.
* **The latency edge is gone.** The client → leader hop costs about as much as Paxos's
  Phase 2. The design is still the cheapest of the leader-based ones per command: no
  ballots on disk and no Phase 1.
* **Assumption this rests on:** a leader never reuses a slot number. The simulator gives
  every leader fresh slots. A real implementation needs slot ids scoped by an epoch that is
  unique across reboots, such as `(node id, monotonic clock)` or a persisted counter. With
  amnesia, a leader that restarted numbering after a blackout would bring back the split
  and the unsafety. This belongs in the spec as an invariant on proposals.

---

## 4. What the comparison says

**1. The spec's mitigation generalizes, and it's the cheap way to be safe.**
`plp` (atomic emergency persist + `LastGoodVote`) produced **zero** violations for all three
protocols in all four profiles, including silent corruption. It also removed every fsync
from the commit path, giving 2–3.5× lower median latency than `sync`. Nominal energy per commit
was 6–18× lower on hyperscale and about 2× lower on edge, where outage retransmissions dominate. The TLC result from your last session ("the atomic Off-write
always overwrites any earlier corrupted flush before it is read") shows up in the running
system too: 0/10 under `edge-silent + plp`.

**2. That result rests entirely on one assumption: the emergency write never fails.**
Set it to 90% (`plp-lossy`) and every protocol becomes unsafe in 2–9 of 10 edge runs. The
TLC hook flags the exact step: a Low→Off where the vote was wiped but `stable` was not
written. Model this in the spec as an explicit `EnergyStepLossy` action and TLC should find
the counterexample on its own.

**3. Under the spec's fault model, per-write fsync is the *weakest* option.**
In the spec, any write made at Low may tear. `sync` makes the most writes at Low, so it
has the most exposure: Raft was unsafe in 10/10 runs. One torn record cuts the log at
that index on reboot, and after a full blackout every node cuts it below already-committed
entries. The trace showed truncation points 1206/1213/1268 on the three nodes, with the
first violation at index 1268. Paxos and Synod keep one record per slot, so a tear loses one
slot, not a suffix (1/10 each). Real systems such as etcd refuse to boot on mid-log
corruption, which turns these violations into unavailability. Protocol-aware recovery
(Alagappan et al., FAST '18) repairs the log from peers instead.

**4. SynodEnergy wins the fast path and loses liveness, which is the TLC `Termination` lasso.**
Synod's leaderless single round trip gives the lowest latency (0.87 ms vs 1.58 ms). With one
node down, though, a contended slot split 1–1 cannot decide until the third node returns.
p99 is 94–211 s against 3–40 ms for Paxos and Raft. That is the `Termination` failure TLC
found, observed with real timings. Ballots and a proposer phase, which turn the design into
Paxos, are what close it.

**5. Amnesia breaks all three protocols the same way.**
`volatile` broke Raft in 10/10 edge runs and Paxos in 9/10, by forgetting `votedFor` or
`promised`/`accepted` across a blackout. Synod was unsafe in 5/10, because it is only
exposed when a stale proposer reaches a node that has forgotten its vote. None of the
three can survive amnesia without help from storage. That is the premise of the spec.

### Side-by-side

| | SynodEnergy (spec0) | Multi-Paxos | Raft |
|---|---|---|---|
| Unit of agreement | one value per slot | one value per slot | log entry |
| Coordination | none: symmetric voters | proposer ballots; stable leader | strong leader, terms |
| Messages per decision (steady state) | 1 round trip, client ↔ voters | 2 hops + leader (Phase 2) | 2 hops + leader (AppendEntries) |
| Conflict resolution | none: split vote waits for every node | highest-ballot value | log matching + up-to-date vote rule |
| Durable before reply | **nothing** (PLP at Low→Off) | `promised`, `accepted` | `currentTerm`, `votedFor`, log |
| Failure model | crash **with amnesia**, energy levels, grid regime, torn/silent writes | crash-recover with reliable stable storage | crash-recover with reliable stable storage |
| Safety status here | TLC (3 nodes, 2 values): holds; sim: holds iff PLP is atomic | proved in literature; sim: holds iff storage holds | proved in literature; sim: holds iff storage holds |
| Liveness | **fails** (TLC lasso; sim p99 ≫ 1 min degraded) | with stable leader | with stable leader + random timeouts |

---

## 5. Suggested next steps for the spec

1. **Add `EnergyStepLossy(n)`**: Low→Off with amnesia but *no* persist. Expect TLC to
   violate `AgreementInv` quickly, matching `plp-lossy` here. This states the PLP
   assumption formally instead of leaving it in a comment.
2. **Let the spec describe write-through**, e.g. a `PersistOnVote` constant that makes `Vote`
   set `stable[n] := v`. Then `sync` traces conform, and the spec can compare the two
   persistence designs directly.
3. **Liveness**: the cheapest fix the sim found is a single proposer per slot (section 3,
   `synod-leader`). In the spec: a `Propose(s, v)` action that is enabled at most once per
   slot, `Vote` restricted to proposed values, and `Termination` under weak fairness of
   Vote/Decide for slots whose proposer is up. Ballots and Prepare/Promise (that is, Paxos)
   are only needed if two proposers may share a slot.
4. **Abrupt High→Off**: the spec always passes through Low. A rack with no UPS, or a PDU
   trip that bypasses it, goes straight to Off. The PLP design then depends on device-level
   capacitors, not on the UPS window.

## Limitations

* Compressed failure rates; three nodes; no network partitions; nominal energy numbers.
* Synod's `Decide` reads live votes globally, as the spec does (shared-memory abstraction).
* Torn writes apply to *any* write made on battery, following the spec's `FlushCorrupt`.
  That is harsher than the usual "only the in-flight write tears" model.
* Raft recovery truncates at the first bad record (etcd-style tail repair) instead of
  refusing to boot.

## Web viewer (Blackout Bench)

`viz/` plays the three protocols side by side on one shared power schedule.

    python3 viz/serve.py          # live: any site, storage policy, seed, length; TLC on demand
    open http://127.0.0.1:8765
    python3 viz/export.py         # static: all 16 site x storage scenarios (seed 1, 1 h) in viz/dist/blackout-bench.html

- `viz/record.py` wraps the simulator's instance methods (no simulator code changed, no extra RNG draws), so a recorded run equals the `run.py` run for the same seed. Checked: identical committed counts, violations and latencies.
- `viz/tlc.py` runs the same trace check as `run.py --trace` and adds each step's simulated time, so the page can jump to the first step that leaves the spec. Its traces are byte-identical to `run.py`'s.
- The page shows the power feed (utility, generator, site bus = spec `regime`, per-node `energy` with battery charge), per-node RAM/disk/unsynced records and roles, throughput, pending commands, violated slots, event logs, an end-of-run comparison, the TLC verdict with the offending spec step, and the 10-seed matrix from `results/summary.csv`.
