# Blackout Atlas: SynodEnergy

A TLA+ specification of an energy-aware consensus protocol, a datacenter simulator
that compares it with Raft and Multi-Paxos under power failures, and two web pages
that present the results.

**The question:** when servers lose power they can forget what they voted for
(amnesia), and the copies of the data stop agreeing. The usual fix is to write
to disk before every reply, which costs energy and latency. SynodEnergy saves
state once, at the moment power runs out, using power-loss-protected storage.
Does that keep the system safe, and what does it cost?

## The pages

| Page | What it shows | View |
|---|---|---|
| Measured results | Headline figures, per-site comparison, all 640 runs as dots, and a briefing on current systems and what changes | [claude.ai](https://claude.ai/artifact/Ffe4EqJ8eHGfHDgLAHPytK), or `docs/index.html` |
| Live simulation | Isometric scene of a substation feeding four datacenters. Racks change state as power fails, messages move between nodes in the protocol's colour, and you can click to zoom into a site | [claude.ai](https://claude.ai/artifact/4MoakoX9tAU97fzrXqFk16), or `docs/live.html` |

The files in `docs/` are standalone copies built from the sources in
`simulations/datacenter/viz/` (`atlas.html`, `live.html`) by
`python3 simulations/datacenter/viz/build_pages.py`. Open them in any browser,
or serve the folder with GitHub Pages.

The live scene is illustrative. Its outages, battery times and conflict odds
are scaled from the simulation so a minute on screen shows an hour of events.
The figures on the results page are measured.

## Headline results (10 seeds × 1 simulated hour per cell)

- With **save at power loss** storage, **0 of 160 runs** had a conflicting
  decision, across Raft, Multi-Paxos, SynodEnergy and SynodEnergy + leader.
- **SynodEnergy + leader** had a conflict in **1 of 160** runs across all four
  storage modes. Raft had one in 64 of 160, Multi-Paxos in 55, plain
  SynodEnergy in 44.
- **7.2× less energy per commit** than Raft writing to disk on every request
  (2.48 vs 17.83 mJ, hyperscale site).
- Edge sites without generators could take work about **61%** of the time,
  whatever the protocol, against 99.8% at a hyperscale campus.

Failure rates are set far above real sites and energy figures are nominal, so
read these as comparisons, not forecasts. Details and caveats:
[`simulations/datacenter/README.md`](simulations/datacenter/README.md).

## Layout

```
spec/SynodEnergy.tla              first draft of the spec
spec0/SynodEnergySpec.tla         current spec (energy levels, amnesia, PLP, leader election, GST)
spec0/SynodEnergySpec.cfg         TLC model: 3 nodes, 2 values
spec0/LEADER_ELECTION.md          step-by-step guide: adding leader election (Part A)
spec0/GST.md                      step-by-step guide: adding the stabilization assumption (Part B)
spec0/RUST_IMPLEMENTATION_PLAN.md plan for growing a Rust implementation out of the spec
simulations/datacenter/           discrete-event simulator, protocols, results, TLC trace check
simulations/datacenter/viz/       Blackout Bench viewer, and the two Blackout Atlas pages
docs/                             standalone builds of the Blackout Atlas pages
```

**Spec status:** `spec0/SynodEnergySpec.tla` is mid-way through the Part B
(GST) changes and does not parse yet. `spec0/GST.md`, Step 0, lists the
remaining fixes. A version with them applied passes all six safety invariants
over 615,556 distinct states.

## Running things

Model-check the spec (needs `tla2tools.jar` from the
[TLA+ tools](https://github.com/tlaplus/tlaplus/releases)):

```sh
cd spec0
java -cp tla2tools.jar tlc2.TLC -workers auto -deadlock SynodEnergySpec
```

Run the simulator (Python 3.10+, standard library only):

```sh
cd simulations/datacenter
python3 run.py --quick --seeds 3     # 15-minute simulated runs
python3 run.py --seeds 10 --trace    # full matrix plus TLC trace checks
```
