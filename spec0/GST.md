# Part B: Adding GST (Global Stabilization Time) to `SynodEnergySpec`

A hands-on guide for the step after leader election, in the same format as
`LEADER_ELECTION.md`. Each step ends with a **TLC checkpoint**. The expected
numbers come from a run on 2026-11-26 (`Node = {n1,n2,n3}`, `Value = {v1,v2}`).

---

## 0. Where you are, and why this step exists

After Part A, safety passes but `Termination` fails with a new lasso:

```
regime flips Good -> Bad -> Good -> ...
nodes power up one at a time, and drop again before a majority is up together
=> BecomeLeader is never enabled => leader = NULL forever => nobody votes
```

Leader election fixed the *divergent votes* problem. What's left is the
*environment* problem: the grid can keep crashing nodes forever, and no protocol
can decide under that (FLP: deterministic asynchronous consensus can't guarantee
progress if crashes never stop).

So you state the honest goal formally:

> **If the environment eventually stops crashing nodes, the protocol decides.**

That "eventually stops" moment is called **GST**, the global stabilization time.
Paxos and Raft papers make the same "eventually synchronous" assumption.

---

## Step 0 (do first): finish Part A in your current file

Your file at `spec0/SynodEnergySpec.tla` already has parts of Part B (`gst` in
`vars`/`TypeOK`/`Init`, `ReachGST`, the B1 guard). It **does not parse yet**.
SANY stops at the empty Phase-1 line. These are every problem found when fixing
a scratch copy until TLC ran clean:

| # | Where | Problem | Fix |
|---|---|---|---|
| 1 | `VARIABLES` | `gst` is used everywhere but never declared. `proposal` also has no trailing comma. | `proposal,` then `gst` on the next line |
| 2 | `VARIABLES` comment | `proposal` is described as "which node is selected as leader". | It's a **value** (the one the leader wants decided), not a node. `leader` holds the node. |
| 3 | `TypeOK` | `leader \in [Node \cup {NULL}]`. Square brackets build functions/records, so this is a syntax error here. Same for `proposal`. | `leader \in Node \cup {NULL}` and `proposal \in Value \cup {NULL}` |
| 4 | `Init` | `leader` and `proposal` have no initial value. | `/\ leader = NULL` and `/\ proposal = NULL` |
| 5 | `BecomeLeader` | The Phase-1 line is empty (`/\` followed by just a comment). | `/\ (Seen(Q) # {} => v \in Seen(Q))` |
| 6 | `BecomeLeader` | `Seen(Q)` is never defined. | `Seen(Q) == {vote[m] : m \in Q} \ {NULL}` above `BecomeLeader` |
| 7 | Order | `Next` uses `BecomeLeader` before it is defined. In TLA+, a definition must come **before** its first use. | Move `Seen`, `BecomeLeader` and `ReachGST` above `Next` |
| 8 | `EnergyStep` | `energy'[n] = "off"` uses lowercase. Strings are case-sensitive, so this is never true and a crashed leader stays leader. | `"Off"`. Otherwise `LeaderPowered` fails. |
| 9 | `EnergyUp` | `gst` is missing from `UNCHANGED`, so it's unconstrained in this action. | Add `gst` |
| 10 | Invariants | The `.cfg` lists `LeaderPowered` and `LeaderHasProposal`, but the spec never defines them (A7). TLC aborts: *"The invariant LeaderPowered ... is not defined"*. | Define both (see A7 in `LEADER_ELECTION.md`) |

> **Habit worth building:** after every edit, run the parser before running TLC.
> In the Toolbox, saving the file runs it automatically. From the command line:
> `java -cp tla2tools.jar tla2sany.SANY SynodEnergySpec.tla`

---

## B1. Energy drops only while the grid is Bad ✅ (already done)

You already have this:

```tla
EnergyStep(n) ==
    /\ regime = "Bad"
    /\ energy[n] # "Off"
    ...
```

**Trade-off to record in the header:** power loss can no longer happen during a
Good regime. You don't lose any fault patterns, though. `Bad` can last as long as
it likes and alternates freely with `Good`, so every amnesia and corruption
sequence is still reachable. The safety run below explores *more* states than
before, which is evidence of that.

Question for you: why does B1 matter for liveness at all? (Hint: without it,
nodes could keep crashing even after the grid is Good forever, so "the grid
stabilizes" wouldn't mean "the nodes stabilize".)

---

## B2. Model GST as a variable plus a fair action

### Why not just write the temporal formula?

The direct version is logically correct:

```tla
Termination == <>[](regime = "Good") => <>decided
```

But TLC's liveness checker builds a tableau (an automaton) for that formula, and
the run hadn't finished after more than 10 minutes. The standard trick is to turn
the *moment* of stabilization into **state**: a boolean that flips once, driven
by a fair action. Then `Termination` stays the plain `<>decided`.

### B2.1 Declare `gst`

Fill in the four places (you've done 3 of these already):

```tla
VARIABLES ..., gst          \* has the environment stabilized yet?
vars == <<..., gst>>
TypeOK == ... /\ gst \in ???
Init   == ... /\ gst = ???
```

<details><summary>Solution</summary>

```tla
TypeOK == ... /\ gst \in BOOLEAN
Init   == ... /\ gst = FALSE
```
</details>

Then add `gst` to the `UNCHANGED` of **every** action other than `ReachGST`.
Same rule as A2: an action that doesn't mention `gst'` leaves it unconstrained.

- [ ] `Vote`
- [ ] `Decide`
- [ ] `BecomeLeader`
- [ ] `EnergyStep` (final `UNCHANGED`)
- [ ] `EnergyUp` ← **missing in your file**
- [ ] `EnterGood`
- [ ] `EnterBad`
- [ ] `Flush`, `FlushCorrupt`, `FlushSilentCorrupt`

### B2.2 Write `ReachGST`

```tla
ReachGST ==
    /\ ???              \* only once
    /\ gst' = ???
    /\ UNCHANGED <<???>>  \* the other 10 variables
```

<details><summary>Solution</summary>

```tla
ReachGST ==
    /\ ~gst
    /\ gst' = TRUE
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal,
                   regime, stable, trueVote, leader, proposal>>
```
</details>

`~gst` is read as "not gst". Once `gst` is TRUE, `ReachGST` is disabled
forever, so GST happens exactly once.

### B2.3 After GST, the grid never goes Bad again

Which action do you guard, and with what?

<details><summary>Solution</summary>

```tla
EnterBad ==
    /\ ~gst
    /\ regime = "Good"
    /\ regime' = "Bad"
    /\ UNCHANGED <<...>>
```
</details>

Note what you **don't** guard: `EnterGood`. After GST you want the grid to be
able to reach Good and stay there.

### B2.4 Wire into `Next` and `Fairness`

```tla
Next ==
    ...
    \/ EnterBad
    \/ ReachGST

Fairness ==
    /\ WF_vars(ReachGST)        \* the environment eventually stabilizes
    /\ WF_vars(EnterGood)
    ...
```

**Why WF (weak) is enough here, when `BecomeLeader` needed SF:** `ReachGST` is
enabled whenever `~gst`, and nothing else can disable it. It stays enabled
*continuously* until it fires, which is exactly the case WF covers.
`BecomeLeader` flickers as nodes crash and recover, so it needed SF.

### B2.5 Say what you assumed

Add a `GST` section to the header comment, in the style of your
`TWO FOLLOW-UP EXTENSIONS` block. Be explicit:

> `WF_vars(ReachGST)` is an **environment assumption**, not a protocol property.
> It's the "eventually synchronous" assumption from the Paxos/Raft literature.
> Without it, `Termination` is unprovable (FLP), and the Part A lasso is the
> counterexample.

---

## Why `Termination` should now pass (the proof chain)

Read this top to bottom. Each line relies on one fairness clause:

1. `WF(ReachGST)`: GST eventually happens, so `EnterBad` is disabled forever.
2. `WF(EnterGood)`: if the grid is Bad it goes Good, and now it stays Good.
3. B1: in Good, `EnergyStep` is disabled, so no node ever loses power again.
4. `SF(EnergyUp(n))` for each n: every node climbs back to High.
5. All 3 nodes are powered, so a powered majority exists. `SF(BecomeLeader)`
   elects a leader, which picks a `proposal` by the Phase-1 rule.
6. `SF(Vote(n, _))`: every unvoted node votes for the proposal.
7. A quorum holds one value, and `SF(Decide)` decides.

If TLC still finds a lasso, find the step in this chain where the trace stops
moving. That tells you which fairness clause or guard is wrong.

---

## ✅ Checkpoint B

Run safety first. Make a second config with `INIT Init` / `NEXT Next`, the same
`CONSTANTS` and `INVARIANTS`, and **no** `PROPERTY`.

| Check | Expected result |
|---|---|
| Parser (SANY) | No errors |
| Safety: `TypeOK, SafetyInv, AgreementInv, Validity, LeaderPowered, LeaderHasProposal` | **Pass**, **615,556** distinct states, depth **25** (about 5 s with `-workers auto`) |
| `Termination` (full `Spec`) | **Pass**: "Model checking completed. No error has been found." |

**Budget for the liveness run.** Exploring the states is fast, but the temporal
check with 11 fairness conditions (most of them SF) took **about 2 hours** on an
8-core Mac. While you iterate, check safety only. Run liveness once at the end,
from the command line:

```
java -cp tla2tools.jar tlc2.TLC -workers auto -deadlock SynodEnergySpec
```

**Interpreting failures:**

| Symptom | Likely cause |
|---|---|
| `LeaderPowered` violated, leader is Off | `"off"` typo in `EnergyStep` (fix #8) |
| State count much higher than 615,556 | `gst` (or another variable) missing from some `UNCHANGED` |
| `Termination` lasso with `regime` still flipping to Bad | `EnterBad` not guarded by `~gst`, or `ReachGST` missing from `Next`/`Fairness` |
| `Termination` lasso with nodes still crashing in Good | B1 guard missing from `EnergyStep` |
| `Termination` lasso with `leader = NULL` and all nodes High | `BecomeLeader` fairness is WF, or uses `\A n` instead of `\E n` |

---

## Order of work (recap)

1. Step 0 fixes → SANY parses → Checkpoint A safety passes (with GST pieces in).
2. B2.1–B2.4 → safety passes at 615,556 states.
3. B2.5 header comment.
4. One full liveness run → `Termination` passes.

## Next after this

See §4 of `LEADER_ELECTION.md`: per-node `leaderOf` (to model split-brain, which
needs terms), multi-ballot voting (real Paxos, needed once `Node` has 4 members
and a 2–2 split can happen), and message passing. In the Rust plan, this
step is milestone **M6**, and **M7 (real storage)** comes next.
