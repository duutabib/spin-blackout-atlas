# Blackout Atlas Live: redesign notes

This is how each point of feedback on the first version of the live simulation
was read, what was found in the code and data, and what changed.

Live page: https://claude.ai/artifact/4MoakoX9tAU97fzrXqFk16 (source: `live.html`)

---

## The core problem, before any single fix

The page was meant to argue that **SynodEnergy + leader lets a datacenter keep
running longer than today's protocols**. The old scene could not show that, for
two reasons:

1. **Battery drain didn't depend on the protocol.** Every rack emptied its
   battery at the same fixed rate whatever it ran. So "runs longer" could not
   appear, however long you watched.
2. **The four plinths were four different sites running the same protocol.**
   To compare protocols you had to switch, wait, and remember what the last one
   looked like.

So this is a redesign, not a patch. The guiding rule:

> **One storm, four identical sites, four protocols.** The only difference
> between plinths is the protocol, so every difference you see is the
> protocol's doing.

---

## What the measured data actually supports

Before rebuilding the argument, I checked it against `results/summary.csv`.
The honest version is narrower than "always longer" and more interesting:

| Condition (edge site) | Raft / Multi-Paxos | SynodEnergy + leader |
|---|---|---|
| Emergency save always works | Safe without per-request disk writes, ~13.5 mJ | Same, ~13.5 mJ |
| Emergency save fails 1 in 10 | Conflicts in 3 and 6 of 10 runs, so they must write to disk on every request (27.8 and 31.7 mJ) to stay safe | Safe, 0 of 10, at 13.5 mJ |
| No emergency save (memory only) | Conflicts in 10 and 9 of 10 runs | Safe, 0 of 10 |
| Campus with generators | Small gap: generators keep racks up, so skipping disk writes is already safe | Small gap |

**The argument:** today's protocols are only cheap when the save-at-power-loss
hardware never fails. Otherwise they have to pay for a disk write on every
request. SynodEnergy + leader doesn't, so the same battery or fuel tank lasts
longer.

The page says this, and it also says when it **isn't** true. With "Emergency
save: Always works", the verdict reads "Raft is just as efficient", and on the
campus setting it says the gap is small. A policy audience will trust the
claim more for seeing where it stops.

---

## Feedback, point by point

### 1. "The simulation is not realistic"

| What was unrealistic | Change |
|---|---|
| Battery drained at a fixed rate, whatever the work | Rack power = fixed load + replication work. Work is scaled by each protocol's **measured** energy per request (`mJ`). Battery and fuel drain in proportion to power. |
| Generators never ran out | Each generator has a **fuel tank** (lever: 10 min / 30 min / 2 h) that drains with load. An empty tank sends racks back to battery, and then they go dark. |
| No start-up gap | The UPS takes over **at once**; generators come online **about 1 minute later**, as in real sites. Generators fail to start 1 time in 10. |
| Every rack battery was identical | Batteries vary in health (edge ±25%, campus ±5%), so racks on a plinth die one by one and the majority is lost before the site goes dark. |
| Abrupt switch back to mains | A short **transfer period**: when the grid is steady again the load moves back to mains and the generator stops. |
| Recharge was instant-ish | Batteries recharge over 12–20 minutes, so back-to-back outages hurt. |

The time scale is still compressed (1 second = 1 minute, messages slowed down
so you can see them). The footnote says so.

### 2. "It runs on generators and switches back to mains; it's not clear why"

The switching was always caused by the grid, never by the protocol, but nothing
on the page said so. Now:

- The **"What just happened" log** narrates every switch in plain words: *Grid
  lost for 18 min. Batteries take over at once while generators start* →
  *Generators running* → *Raft: generator out of fuel; back on battery* →
  *Grid steady: switched back to mains, generators stop.*
- A **"How power switches" line** under the timeline states the whole chain
  and says outright: *the protocol never switches power; it sets how much
  energy each request costs, so it sets how long the fuel and batteries last.*
- The **chip** at the top of the stage shows the grid state and how long it has
  been down.

This also turns the user's question into the argument: generators *do* run
out, and they run out **later** for SynodEnergy + leader.

### 3. "The core argument isn't evident"

Three places now carry it, from glance to detail:

1. **Verdict sentence** (top of the panel), rebuilt from the current
   conditions, for example: *"On the same battery, SynodEnergy + leader keeps
   the racks running 22% longer than Raft, the best of today's protocols here:
   12 min against 10 min. To stay safe, Raft needs a disk write every request
   rule (27.8 mJ per request). SynodEnergy + leader stays safe with save at
   power loss, may fail (13.5 mJ)."*
2. **Service timeline**: one row per protocol across the last 90 minutes.
   During each outage the SynodEnergy + leader bar visibly stays filled after
   the others go empty. This is the picture that makes "longer runs" obvious.
3. **The scene itself**: the four plinths go through the same outage at once.
   You watch Raft's and Paxos's racks turn grey while the blue plinth is still
   gold (on battery).

The comparison is fair by construction: same grid events (one shared random
stream), same battery sizes, same battery-health spread.

### 4. "Reduce the metrics to the essential ones"

Old: per-site cards with commits, conflicts and joules; a node table; a
four-column measured table; a live tally with five columns; an event log.

New: **one four-row scoreboard, four numbers per protocol**, each answering a
question a policy reader would ask:

| Metric | Question it answers |
|---|---|
| **Runs on backup** | How long does a full battery (plus tank) last? *The core claim.* |
| **Uptime** | What share of the time could the site actually serve requests? |
| **Energy per request** | Why does it last longer? (measured) |
| **Conflicts** | Did it stay correct? Live count, plus the measured "x of 10 runs" beneath |

Under each protocol name sits the **storage rule it needed** ("Disk write every
request", "Save at power loss, may fail"). That one line explains *why* the
numbers differ. Dropped: commits, disk-write counts, joule totals, latency,
the per-node table. They were accurate but didn't move the argument.

### 5. "Be able to play with the levers"

Nine levers, all discrete, so every setting maps to something real or measured:

| Lever | Options | Drives |
|---|---|---|
| Site | Edge cabinet / Campus + generator | Which measured profile; generator present |
| Outage length | 5 min / 20 min / 1 hour | Scene |
| Outages | Rare / Frequent | Scene |
| Battery | 5 / 10 / 20 min | Scene and "Runs on backup" |
| Generator fuel | 10 min / 30 min / 2 h (campus only) | Scene and "Runs on backup" |
| Workload | Light / Busy / Peak | Share of rack power spent on replication (15/35/55%) |
| Emergency save | Always works / Fails 1 in 10 / Not fitted | Which **measured** storage results apply |
| Torn writes | None / Caught / Silent (edge only) | Which **measured** fault profile applies |
| Storage rule | Cheapest safe / Disk every request / Skip disk writes | What each protocol is allowed to do |

**"Cheapest safe"** (the default) is the key lever: for each protocol it picks
the lowest-energy storage rule that had **zero conflicts in the measured runs**
under the current conditions. That is what a careful operator would do. The
other two settings show the two failure modes: everyone paying for disk writes,
and everyone skipping them and some producing conflicts.

Levers that don't apply are disabled and say why (edge cabinets have no
generator; torn-write variants were only measured at the edge).

Good things to try: Workload → Peak (the gap widens to ~39%); Emergency save →
Always works (the gap closes, honestly); Storage rule → Skip disk writes with
Emergency save → Not fitted (conflicts pile up everywhere except SynodEnergy +
leader); Campus + 1-hour outage + 10 min fuel (generators run dry).

### 6. "Mains flow sometimes looks like generator flow"

The bug was real: the **generator cable, its lamp and the switchgear lamp were
drawn in the battery amber**, and racks on generator were coloured as if on
battery. Fix: **one colour per power source, used for everything that carries
or shows that source**:

| Source | Colour | Where it appears |
|---|---|---|
| Mains | Green | Feeder cables (flowing), rack tops, switchgear lamp, LEDs, timeline stripe |
| Generator | Orange | Generator→switchgear cable (flowing), fuel gauge, rack tops, lamps, stripe |
| Battery | Gold | Battery cabinet→racks cable (flowing), battery gauges, rack tops, pulsing plinth edge, stripe |
| Off | Slate | Dead cables (thin dashes), dark racks |

A cable either carries power, drawn as flowing dashes in its source colour with
a halo, or it's dead, drawn as thin grey dashes. There is no third state.
Protocol colours (purple, pink, teal, blue) are used **only** for protocol
things: plinth stripe, messages, leader marker, timeline bar, scoreboard dot.
Red is used only for conflicts and failures.

---

## Engineering notes

- **Model kept separate from the scene.** `storageFor()` and `model()` are
  pure functions of the levers and the measured table. The scene, scoreboard
  and verdict all read from them, so the numbers can't disagree.
- **Fair comparison by construction.** Grid events come from one shared random
  stream, so all four plinths see identical outages. Each protocol has its own
  stream for protocol choices.
- **Fixed step.** The simulation advances in steps of at most 0.05 minutes,
  whatever the speed or frame rate, so 4× gives the same results as 1×, only
  faster.
- **The DOM updates at 4 Hz**; only the canvas redraws every frame.
- **Headless test** (JavaScriptCore with DOM and canvas stubs) runs every lever
  combination for 2–4 simulated hours, and checks the verdict text and that no
  exceptions occur. Example results (edge, defaults): backup lasts Raft 10.0,
  Paxos 9.5, SynodEnergy 10.3, SynodEnergy + leader 12.2 minutes. With
  Emergency save → Not fitted and Skip disk writes, over 2 hours: conflicts
  Raft 8, Paxos 7, SynodEnergy 5, SynodEnergy + leader 0.
- **Accessibility:** levers are real buttons with `aria-pressed`, grouped and
  labelled; disabled levers explain themselves; reduced-motion users get a
  paused, pre-run scene; colour is never the only signal (status text on every
  card, labelled timeline rows).

## Assumptions to state when presenting

- Energy per request is **nominal** (5 mJ per disk write, 0.2 mJ per message).
  It is right for comparing protocols, not as absolute watts.
- "Workload" sets how much of rack power goes on replication. At **Light**
  (15%) the runtime gain is small (~8%); at **Peak** (55%) it is ~39%. The
  claim scales with how write-heavy the site is.
- Conflict odds in the scene are scaled up from the measured runs so they
  appear within minutes. The scoreboard's "x of 10" is the measured figure.
