# Adding Leader Election to `SynodEnergySpec`

A hands-on guide for adding leader election to `spec0/SynodEnergySpec.tla` yourself.
Each step ends with a **TLC checkpoint** so you know whether the step worked.
The expected numbers come from running exactly this design on 2026-11-10
(`Node = {n1,n2,n3}`, `Value = {v1,v2}`).

---

## 0. Why: what the current Termination lasso shows

Running TLC on the current spec, safety passes but `Termination` fails with a lasso
(a loop that repeats forever). The key moment:

```
State 8:  vote   = (n1 :> NULL @@ n2 :> NULL @@ n3 :> v2)    \* n2 just went Off (v2 safe in stable[n2])
          energy = (n1 :> "High" @@ n2 :> "Off" @@ n3 :> "Low")
State 9:  vote   = (n1 :> v1   @@ n2 :> NULL @@ n3 :> v2)    \* <-- n1 votes v1, a DIFFERENT value
...
Back to state 9: n2 and n3 (both v2) take turns being powered, never up at the same time.
```

Two separate problems together cause this lasso:

| # | Problem | Seen in the trace | Fix |
|---|---|---|---|
| 1 | **Divergent votes.** Each node picks its own value. | n1 votes `v1` while n2 and n3 hold `v2`. Now `v2` needs n2 and n3 *both* up. | **Leader election** (Part A) |
| 2 | **Endless power churn.** The environment can keep nodes from ever being up at the same time. | n2 and n3 alternate being Off. | **Stability assumption** (Part B) |

> **Heads-up:** leader election alone does **not** make `Termination` pass.
> After Part A, TLC finds a *new* lasso caused by problem #2 alone (every node
> powers up by itself, so no powered majority ever forms). That failure is
> expected. It is FLP showing up in your model: asynchronous consensus with
> crashes cannot guarantee progress unless the environment eventually
> stabilizes. Part B states that stabilization explicitly.

---

## 1. Design decisions (made before writing any TLA+)

Keep the existing **shared-memory abstraction**: actions read other nodes' state directly.

| Decision | Choice | Why |
|---|---|---|
| Represent the leader | One global `leader \in Node \cup {NULL}` | Smallest change. Downside: "at most one leader" is true by construction, so this model **cannot** express split-brain (see §4). |
| Store the proposal | Global `proposal \in Value \cup {NULL}` | It acts as the leader's volatile memory and is wiped when the leader crashes. |
| Election rule | A powered node becomes leader if a **powered majority including it** exists | Shared-memory stand-in for "collected a quorum of promises". |
| Choosing the proposal | If anyone in that quorum already voted, the leader **must adopt one of those values**. Otherwise it picks freely. | Paxos Phase 1 ("adopt what you've seen") in miniature. It stops a new leader from steering away from a value that is already winning. |
| Ballots/terms | **Not added.** `maxBal` stays `{0,1}` | Each node still votes at most once, and keeps that vote across crashes thanks to the atomic persist. So Agreement still rests on quorum intersection. Terms become necessary only with re-voting (§4). |
| Losing the leader | **Inside `EnergyStep`'s → Off branch** (atomic) | Same lesson as the atomic persist: there is no window in which a dead node is still "leader". |

---

## Part A: Leader election

### A1. Declare the state

1. `VARIABLES`: add `leader` and `proposal` (with comments like the others).
2. `vars`: append `leader, proposal`.
3. `TypeOK`:
   ```tla
   /\ leader   \in Node  \cup {NULL}
   /\ proposal \in Value \cup {NULL}
   ```
4. `Init`: both start as `NULL`.

### A2. Thread them through every `UNCHANGED`

Recall the bug fixed earlier: a primed variable an action doesn't mention is
**unconstrained**, not unchanged. Append `leader, proposal` to the `UNCHANGED` of:

- [ ] `Vote`
- [ ] `Decide`
- [ ] `EnergyUp`
- [ ] `EnterGood`
- [ ] `EnterBad`
- [ ] `Flush`
- [ ] `FlushCorrupt`
- [ ] `FlushSilentCorrupt`
- [ ] **not** `EnergyStep`: it gets its own handling in A4.

**Checkpoint A1–A2:** until A4 is done, add `leader, proposal` to `EnergyStep`'s
final `UNCHANGED` temporarily, then run TLC with the invariants. Everything passes
and the distinct-state count matches your previous run (**59,778**), because
the new variables never change yet. If the count *grows*, some action is missing them.

### A3. Write `BecomeLeader(n)`

Helper: the values already voted by members of `Q`:

```tla
Seen(Q) == {vote[m] : m \in Q} \ {NULL}
```

Try filling the `???` yourself:

```tla
BecomeLeader(n) ==
    /\ leader = NULL
    /\ Powered(n)
    /\ \E Q \in SUBSET Node :
         /\ n \in Q
         /\ ???                         \* Q is a majority
         /\ ???                         \* every member of Q is powered
         /\ \E v \in Value :
              /\ ???                    \* Phase-1 rule
              /\ proposal' = v
    /\ leader' = n
    /\ UNCHANGED <<???>>                \* the 8 original variables
```

<details><summary>Solution</summary>

```tla
BecomeLeader(n) ==
    /\ leader = NULL
    /\ Powered(n)
    /\ \E Q \in SUBSET Node :
         /\ n \in Q
         /\ Cardinality(Q) >= Quorum
         /\ \A m \in Q : Powered(m)
         /\ \E v \in Value :
              /\ (Seen(Q) # {} => v \in Seen(Q))
              /\ proposal' = v
    /\ leader' = n
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, regime, stable, trueVote>>
```
</details>

Things to think about:
- `Seen(Q)` reads **live** `vote`, not `stable`. That works because the members
  of `Q` are powered, and a powered node's restored vote is already in `vote`
  (`EnergyUp` restores it).
- Why `=>` and not `IF/THEN/ELSE`? Both work. The implication says "free choice
  when nothing has been seen" with no extra branch.

### A4. Leader loss in `EnergyStep`

When the leader drops to Off, leadership and its proposal vanish **in the same step**.
Replace `EnergyStep`'s last line `/\ UNCHANGED <<decided, decisionVal, regime, trueVote>>`
with:

```tla
    /\ IF energy'[n] = "Off" /\ leader = n
       THEN /\ leader'   = NULL
            /\ proposal' = NULL
       ELSE UNCHANGED <<leader, proposal>>
    /\ UNCHANGED <<decided, decisionVal, regime, trueVote>>
```

Question for you: why is it fine that a leader at `"Low"` stays leader? (Hint:
`Powered` counts Low as powered, and A7's invariant only checks that the leader
is powered.)

### A5. Constrain `Vote`

Nodes may only vote for the current leader's proposal. Add two guards to `Vote(n, v)`:

```tla
    /\ leader # NULL
    /\ v = proposal
```

Keep the signature `Vote(n, v)` so `Next` and the existing fairness clause
`SF_vars(\E v \in Value : Vote(n, v))` still work unchanged.

### A6. Wire into `Next` and `Fairness`

```tla
Next == ...
    \/ (\E n \in Node : BecomeLeader(n))
    ...

Fairness ==
    /\ SF_vars(\E n \in Node : BecomeLeader(n))   \* SOME node eventually leads
    ...
```

Use fairness on "*some* node becomes leader", not `\A n : SF_vars(BecomeLeader(n))`.
It's the same pitfall you fixed for `Vote(n, v)`: once n1 is leader,
`BecomeLeader(n2)` is disabled, so requiring each node to eventually lead would
demand behaviors that contradict each other.

### A7. New invariants

```tla
LeaderPowered     == leader # NULL => Powered(leader)
LeaderHasProposal == (leader = NULL) <=> (proposal = NULL)
```

Add both to `INVARIANTS` in the `.cfg`.

### ✅ Checkpoint A

Run safety first (a config with `INIT Init` / `NEXT Next` and no `PROPERTY`), then the full spec.

| Check | Expected result |
|---|---|
| Safety: `TypeOK, SafetyInv, AgreementInv, Validity, LeaderPowered, LeaderHasProposal` | **Pass**, **307,778** distinct states |
| `Termination` | **Fails** with a new lasso: after `EnterGood`, nodes power up **one at a time**, so `BecomeLeader` is never enabled (no powered majority), `leader` stays `NULL` forever, and no one votes. |

If `Termination` fails with a *divergent-vote* trace like §0's instead, your
`Vote` guard (A5) is wrong.

---

## Part B: Stability assumption (global stabilization time, GST)

The goal is to say formally: **"if the environment eventually stops crashing nodes,
the protocol decides."** That is the strongest statement any consensus protocol
can make (FLP).

### B1. Energy drops only when the grid is Bad

Add one guard to `EnergyStep`:

```tla
EnergyStep(n) ==
    /\ regime = "Bad"
    /\ energy[n] # "Off"
    ...
```

Trade-off to record in the header comment: this removes "power loss during a
Good regime". Since `Bad` can last arbitrarily long and alternates freely, every
amnesia/corruption pattern is still reachable. The safety check shows this:
it still passes, over more states (see Checkpoint B).

### B2. Model GST explicitly

The first idea, checking `<>[](regime = "Good") => <>decided`, is logically
correct, but TLC's liveness checker builds a tableau for it and the run was
still unfinished after more than 10 minutes. The standard trick is to model the
moment of stabilization as a **variable plus a fair action**:

1. New variable `gst` (BOOLEAN), `Init`: `gst = FALSE`, `TypeOK`: `gst \in BOOLEAN`,
   added to `vars` and **every** `UNCHANGED` (including `BecomeLeader` and
   `EnergyStep`'s final one).
2. The action:
   ```tla
   ReachGST ==
       /\ ~gst
       /\ gst' = TRUE
       /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal,
                      regime, stable, trueVote, leader, proposal>>
   ```
3. After GST the grid never goes Bad again. Guard `EnterBad` with `/\ ~gst`.
4. `Next`: add `\/ ReachGST`. `Fairness`: add `/\ WF_vars(ReachGST)`.

Now `Termination == <>decided` stays a plain property. The reasoning: GST
eventually happens. Then `WF(EnterGood)` makes the grid Good forever, nodes stop
dropping (B1), and `SF(EnergyUp)` brings every node back to High. Then a powered
majority exists, `SF(BecomeLeader)` elects a leader, `SF(Vote)` makes nodes vote
for its proposal, and `SF(Decide)` decides.

> Be honest about this in the spec's header: `WF_vars(ReachGST)` is an
> **environment assumption**, not a protocol property. It is the same thing as
> the "eventually synchronous" assumption Paxos and Raft papers make.

### ✅ Checkpoint B

| Check | Expected result |
|---|---|
| Safety (all 6 invariants) | **Pass**, **615,556** distinct states, depth 25 |
| `Termination` | **Pass**: "Model checking completed. No error has been found." over the same 615,556 states |

Liveness checking is far slower than safety here. Exploring the states took
about 5 minutes, but the full temporal check took **about 2 hours** on an
8-core Mac, because there are 11 fairness conditions (most of them `SF`).
While you're iterating, check safety only (a config with `INIT`/`NEXT` and no
`PROPERTY`). Run the full liveness check once at the end. A start-to-finish
run is easiest from the command line:
`java -cp tla2tools.jar tlc2.TLC -workers auto -deadlock SynodEnergySpec`.

---

## 2. Final `.cfg`

```
SPECIFICATION Spec

CONSTANTS
    Node = {n1, n2, n3}
    Value = {v1, v2}
    NULL = NULL
    CORRUPT = CORRUPT
    EnergyLevel = {"High", "Low", "Off"}

INVARIANTS
    TypeOK
    SafetyInv
    AgreementInv
    Validity
    LeaderPowered
    LeaderHasProposal

PROPERTY
    Termination
```

## 3. Order of work (recap)

1. A1–A2 → checkpoint (state count unchanged)
2. A3–A7 → Checkpoint A (safety passes, Termination fails *differently*)
3. B1–B2 → Checkpoint B
4. Update the header comment: add "LEADER ELECTION" and "GST" sections, mirroring
   the style of your "TWO FOLLOW-UP EXTENSIONS" block, including the
   B1 trade-off and the environment-assumption caveat.

## 4. Known limitations / next steps

- **No split-brain.** A single global `leader` makes uniqueness trivially true. To
  model "two nodes both *believe* they're leader" (the classic real-world bug),
  replace it with per-node `leaderOf \in [Node -> Node \cup {NULL}]` and check an
  invariant about overlapping terms. That is where **terms** become essential.
- **No re-voting.** With `maxBal \in {0,1}`, a stuck split can't be repaired. With 3
  nodes and 2 values, a full set of votes always contains a majority, so this
  never bites. With `Node = {n1..n4}` (quorum 3), a 2–2 split would be stuck
  forever. Fixing that means multi-ballot voting, which is real Paxos (Phase 1
  promises + Phase 2 accepts with ballot comparison).
- **Not message passing.** `Seen(Q)` reads other nodes' memory directly. A message
  version would add `Prepare/Promise` messages, and lost messages would become
  another fault the energy model could cause.
