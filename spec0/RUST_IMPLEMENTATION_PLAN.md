# Implementing `SynodEnergySpec` in Rust

A hands-on plan for turning `spec0/SynodEnergySpec.tla` into a Rust program yourself.
Like `LEADER_ELECTION.md`, every milestone ends with a **checkpoint**: a number or a
test result that tells you the step worked.

The checkpoint numbers in M0–M3 were measured on 2026-11-21 with TLC 2.19 and a
throwaway Rust port of the current spec (`Node = {n1,n2,n3}`, `Value = {v1,v2}`). The
Part A/B numbers in M6 come from the 10 Nov run in `LEADER_ELECTION.md` and were not
re-measured.

---

## 0. The big idea: grow the program out of the spec

Don't start with networking. Start with a **pure Rust copy of the spec**: the same
state, the same actions, the same invariants, with no I/O. Prove it matches TLC by
**counting states**: your Rust explorer must find exactly the numbers TLC finds. Only
then add the real-world parts (disk, threads, network) one at a time, each behind an
interface you can swap for a fault-injecting fake.

```
M0 toy warm-up ─► M1 types ─► M2 actions ─► M3 explorer (= TLC counts)
                                                │
          M6 leader + GST ◄─ M5 TLC trace check ◄─ M4 random simulator
                │
                └─► M7 real storage ─► M8 nodes as actors ─► M9 network (optional)
```

The spec right now is the **base 8-variable version**. Leader election from
`LEADER_ELECTION.md` hasn't been applied yet. Implement the base spec first (M1–M5) and
add leader election in M6, *after* you've changed the TLA+ and re-run TLC.

---

## 1. First decision: which spec variables are the program, and which aren't

The spec mixes three kinds of state. Your Rust code must keep them apart, or a real
node will end up "reading" things it can't know.

| Spec variable | Kind | Where it lives in Rust |
|---|---|---|
| `vote[n]`, `maxBal[n]` | **Node state** (volatile registers) | Inside each node's struct |
| `stable[n]` | **Node storage** (survives power loss) | Behind a `Storage` trait (in memory first, a file in M7) |
| `energy[n]`, `regime` | **Environment** | The simulator / fault injector. A node never stores these. It only *reacts* to "power low" / "power lost" events. |
| `decided`, `decisionVal` | **Observer** (global in the spec) | The harness/learner. A real system has per-node "learned" state. |
| `trueVote[n]` | **Ghost** (spec-only) | Test harness only. **No behavior may read it**; only the `Validity` check does. |
| `leader`, `proposal` (M6) | Node state of the leader | Global in the spec, per-node in a real system (that's where split-brain comes from) |

For M1–M6 all of these sit in one `State` struct, because you're mirroring the spec.
The split matters from M7 on.

---

## 2. Rust you need, in the order you need it

You don't need all of Rust up front. Learn each row when you reach its milestone.
"Book" means *The Rust Programming Language* (doc.rust-lang.org/book); *Rust by
Example* is a good companion.

| Milestone | Rust concepts | Why this spec needs them | Book |
|---|---|---|---|
| M0–M1 | `cargo new`, `cargo run`, `cargo test`, modules (`mod`, `pub`) | Project skeleton | ch. 1, 7 |
| M0–M1 | `struct`, `enum`, `Option<T>`, `match`, `if let` | `Energy`, `Stored`, `NULL` → `None`, `CORRUPT` → enum variant | ch. 5, 6 |
| M0–M1 | `#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]` | `Hash + Eq` let a state go in a `HashSet` (TLC's "seen" set) | ch. 5, App. C |
| M0–M1 | Fixed arrays `[T; N]`, `const` | `[Node -> X]` functions with a fixed `Node` set | ch. 3 |
| M1–M2 | Ownership, borrowing (`&State`), `.clone()` | Actions take `&State` and return a new `State`, like `x' = …` | ch. 4 |
| M2 | `#[test]`, `assert!`, `assert_eq!` | One test per action guard, one per invariant | ch. 11 |
| M3 | `HashSet`, `VecDeque`, iterators (`.iter().filter().count()`), closures | BFS explorer, `HasQuorum` | ch. 8, 13 |
| M4 | Crates and `Cargo.toml` deps; the `rand` crate with a **seeded** RNG | Reproducible random runs (same seed → same run) | ch. 14 |
| M5 | `serde` + `serde_json` | Exporting traces for TLC | crate docs |
| M7 | `Result<T, E>`, the `?` operator, custom error enums | Disk I/O can fail | ch. 9 |
| M7 | `trait`, generics (`fn run<S: Storage>(…)`) or `Box<dyn Storage>` | Swap the real disk for a fault-injecting fake | ch. 10, 17 |
| M7 | `std::fs::File`, `sync_all()`, `std::fs::rename`; the `crc32fast` crate | Durable, checksummed writes | std docs |
| M8 | Threads, `std::sync::mpsc` channels; or a single-threaded event loop | Nodes as independent actors | ch. 16 |
| M9 | `tokio` (async/await), TCP, `tracing` for logs | Real network | tokio tutorial |

Leave `async`, lifetimes beyond the basics, and macros for later; the first eight
milestones don't need them. For crate versions, check crates.io when you add a crate.
The `rand` API in particular changed between 0.8 and 0.9, so follow the docs for the
version you install.

---

## 3. Translation table: TLA+ → Rust

| TLA+ | Rust | Note |
|---|---|---|
| `CONSTANT Node = {n1,n2,n3}` | `const N: usize = 3;` with nodes as `0..N` | `n1` = index 0 |
| `NULL` | `Option::None` | The type checker forces you to handle "no vote" |
| `CORRUPT` | `enum Stored { Empty, Val(Value), Corrupt }` | `stable` has three cases, so an enum, not `Option` |
| `EnergyLevel` | `enum Energy { High, Low, Off }` | `ASSUME EnergyLevel = …` comes for free |
| `[Node -> X]` | `[X; N]` | |
| `TypeOK` | Mostly **the types themselves** | Only `maxBal ∈ {0,1}` needs a check, since `u8` allows 2..255 |
| An action, e.g. `Vote(n, v)` | `Action::Vote(n, v)` plus a case in `step` | |
| The guard (`/\ maxBal[n] = 0 …`) | `step` returns `None` when it's false | `None` = "not enabled" |
| `x' = …` with `UNCHANGED` | `let mut t = s.clone(); t.x = …; Some(t)` | See the warning below |
| `Next == \/ … \/ …` | `fn successors(s) -> Vec<(Action, State)>` | Loop over every action × parameter |
| `\E n \in Node` | `for n in 0..N` | |
| `\E Q \in SUBSET Node` (M6) | `for mask in 0u32..(1 << N)` | Bit `i` set = node `i` in `Q` |
| `CHOOSE v \in Value : P(v)` | First `v` in a fixed order that satisfies `P` | Picking the first value matched TLC's counts exactly |
| Invariant | `fn agreement_inv(s: &State) -> bool` | |
| `WF` / `SF` fairness | **Not in the core.** It's a scheduler policy in the simulator (M4). | Safety code never mentions fairness |

> **Watch out: Rust flips the `UNCHANGED` trap.** In TLA+, forgetting a variable in
> `UNCHANGED` leaves it *unconstrained*. In Rust, `s.clone()` copies everything, so you
> can't do that, but you can forget to **change** something (e.g. not writing
> `stable` in the Low→Off branch). The state count in M3 catches both kinds of mistake.

### Skeleton (types and signatures only; you write the bodies)

```rust
// src/spec.rs
pub const N: usize = 3;
pub type Node = usize; // 0..N

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub enum Value { V1, V2 }
pub const VALUES: [Value; 2] = [Value::V1, Value::V2]; // fixed order = CHOOSE order

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub enum Energy { High, Low, Off }

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub enum Regime { Good, Bad }

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub enum Stored { Empty, Val(Value), Corrupt } // NULL | Value | CORRUPT

#[derive(Clone, PartialEq, Eq, Hash, Debug)]
pub struct State {
    pub vote: [Option<Value>; N],
    pub max_bal: [u8; N],
    pub energy: [Energy; N],
    pub decided: bool,
    pub decision_val: Option<Value>,
    pub regime: Regime,
    pub stable: [Stored; N],
    pub true_vote: [Option<Value>; N], // ghost: only invariants may read this
}

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub enum Action {
    Vote(Node, Value),
    Decide,
    EnergyStep(Node),
    EnergyUp(Node),
    Flush(Node),
    FlushCorrupt(Node),
    FlushSilentCorrupt(Node, Value),
    EnterGood,
    EnterBad,
}

impl State {
    pub fn init() -> State { todo!() }
}

/// One TLA+ action: `None` if its guard is false, otherwise the next state.
pub fn step(s: &State, a: Action) -> Option<State> { todo!() }

/// `Next`: every enabled (action, parameters) pair and its successor.
pub fn successors(s: &State) -> Vec<(Action, State)> { todo!() }

pub fn has_quorum(s: &State, v: Value) -> bool { todo!() }
pub fn last_good_vote(s: &State, n: Node) -> Option<Value> { todo!() }

pub fn type_ok(s: &State) -> bool { todo!() }
pub fn safety_inv(s: &State) -> bool { todo!() }
pub fn agreement_inv(s: &State) -> bool { todo!() }
pub fn validity(s: &State) -> bool { todo!() }
```

Design choice: `step` is a **pure function** (`&State → Option<State>`) instead of a
`&mut self` method. It mirrors `x' = f(x)` exactly, it's trivial to test, and the
explorer needs the old and new state at the same time anyway.

### Suggested layout

```
synod-rs/
├── Cargo.toml
├── src/
│   ├── lib.rs        // pub mod spec; pub mod explore; pub mod sim; pub mod trace;
│   ├── spec.rs       // M1–M2: state, actions, invariants. No I/O, no randomness.
│   ├── explore.rs    // M3: BFS explorer (a mini TLC)
│   ├── sim.rs        // M4: seeded random walks
│   ├── trace.rs      // M5: JSON export for TLC
│   └── bin/
│       ├── explore.rs   // cargo run --release --bin explore
│       └── simulate.rs  // cargo run --release --bin simulate -- --seed 42
└── tests/
    └── counterexamples.rs   // replays of TLC traces as regression tests
```

Start with one crate. Split it into a workspace (`synod-core`, `synod-node`, …) only
when M7/M8 bring in dependencies the core shouldn't have.

---

## 4. Milestones

### M0. Warm-up: the toy model from the state-counting discussion

**Goal:** learn enums, `Hash`, `HashSet` and BFS on a model you've already counted by hand.

1. Port `MiniEnergy` (2 nodes, `energy` + `regime`, the `EnergyStep`, `EnergyUp`,
   `EnterGood` and `EnterBad` rules) into a tiny `State` + `successors`.
2. Write BFS: a `HashSet<State>` (seen) and a `VecDeque<State>` (queue). Count
   "generated" as 1 + every successor produced, and "distinct" as `seen.len()`.
3. Add the Part B variant: a `gst: bool` field, `EnergyStep` only in Bad, `EnterBad` only
   when `!gst`, and a `ReachGST` action.

**✅ Checkpoint M0** (these match the TLC runs of the toys):

| Model | Generated | Distinct |
|---|---|---|
| `MiniEnergy` | 55 | 18 |
| `MiniEnergyGST` | 94 | 36 |

Bonus: print the BFS level of each new state and compare it with the hand-worked table.

### M1. Types, `Init` and invariants

**Goal:** the real `State` from §3, `State::init()`, and the four invariants.

- `has_quorum(v)`: `s.vote.iter().filter(|x| **x == Some(v)).count() >= N / 2 + 1`.
- Write the invariants before any action. Test them on **hand-built states**:
  - A state where `v1` and `v2` both have 2 votes → `safety_inv` is false.
  - `decided` with `decision_val = Some(V1)` while `V2` has a quorum → `agreement_inv` is false.
  - `vote[0] = Some(V2)`, `true_vote[0] = Some(V1)` → `validity` is false.
  - `State::init()` satisfies all four.

**✅ Checkpoint M1:** `cargo test` is green with at least 4 invariant tests.

### M2. Actions

**Goal:** `step` and `successors`, one action at a time, each with its own tests.

Do them in this order (easiest first), copying each guard and update line by line from the `.tla`:

1. `EnterGood`, `EnterBad`
2. `Vote(n, v)`: sets `vote`, `max_bal` **and** `true_vote` together
3. `Decide`: picks the first value in `VALUES` with a quorum (`CHOOSE`)
4. `Flush`, `FlushCorrupt`, `FlushSilentCorrupt(n, v)`: enabled only at `Low`. The
   silent one loops over **all** values, including the node's real vote.
5. `EnergyUp(n)`: from `Off` it restores from `last_good_vote` (`Corrupt` → `None`)
6. `EnergyStep(n)`: **the important one.** High→Low changes only `energy`. Low→Off
   writes `stable[n] = vote[n]` and wipes `vote[n]`/`max_bal[n]` **in the same `step`**.
   That's the atomic persist.

Tests to write per action: the guard is false where it should be (`step` returns `None`),
and the update changes exactly the fields the spec says. For `EnergyStep`, assert that after
Low→Off, `stable[n]` holds the old vote.

**✅ Checkpoint M2:** all action tests green.

### M3. The explorer: match TLC exactly

**Goal:** the BFS from M0, on the real `State`, checking all four invariants on each new
state. Build with `--release`. Debug builds are much slower for this.

**✅ Checkpoint M3** (TLC on the current spec, and the throwaway Rust port, both on 2026-11-21):

| | TLC | Your Rust explorer must print |
|---|---|---|
| Distinct states | 59,778 | **59,778** |
| States generated | 689,994 | **689,994** |
| BFS depth | 16 | 16 (count levels, with `Init` as level 1) |
| `TypeOK`, `SafetyInv`, `AgreementInv`, `Validity` | all pass | all pass |

If your numbers differ:
- **Distinct too high** → some action changes something it shouldn't, or a guard is too loose.
- **Distinct too low** → a guard is too strict, or an action is missing from `successors`.
- **Distinct right, generated wrong** → you're not producing one successor per
  (action, parameter) pair. TLC counts duplicates, e.g. `FlushSilentCorrupt(n, v)`
  for both values even when one of them equals the current vote.
- Debug tip: compare **per-action** counts. Count successors by `Action` variant in
  your explorer, and run TLC with `-coverage 1`, which prints how many states each
  action generated. The action whose numbers differ is the one to fix.

**Mutation test.** Break the atomic persist on purpose (Low→Off no longer writes
`stable`), in **both** the `.tla` and the Rust code. Both must find violations. On
2026-11-21 TLC reported:

| Invariants checked | First violation TLC finds |
|---|---|
| all four | `Validity`, after 6 states: `EnergyStep` → `FlushSilentCorrupt` → `EnergyStep` (Off) → `EnterGood` → `EnergyUp` (a forged vote is restored) |
| without `Validity` | `AgreementInv` |

Your explorer should flag the same invariants. Traces may differ unless your BFS order
matches TLC's, so compare the invariant and the trace length, not the exact states. Then undo the mutation.

> What a matching count does and does not show: it is strong evidence that your
> `successors` *is* the spec's `Next` **for these constants**. It is not a proof for
> other `N` or `Value`, and it says nothing yet about disks or networks.

### M4. Seeded random simulator

**Goal:** run long random behaviors (thousands of steps, too long for BFS) with invariants
checked at every step, reproducible from a seed.

- `rand`'s seedable RNG: `seed → StdRng`. Pick a random entry from `successors(&s)`.
- **Fairness lives here.** A pure random walk is not fair. Add a scheduler policy,
  e.g. "if `Decide` is enabled, take it with probability ≥ p", or "always eventually
  take an enabled `EnergyUp` in Good".
- Use `Vec` and arrays, never `HashMap` iteration, for anything that drives choices.
  `HashMap` order is randomized per process and breaks replay.
- Print the seed on every run. On an invariant violation, dump the trace (M5 format) and exit non-zero.

**✅ Checkpoint M4:**
1. Same seed twice → identical trace. Hash the trace and compare.
2. 1,000 seeds × 10,000 steps on the correct spec → zero violations.
3. With the M3 mutation → the simulator finds a violation within a few seeds.

**Bounded liveness** (a stand-in for `Termination`, which you can't check by
simulation): once you've implemented GST in M6, assert "after GST, `decided` within K steps"
under the fair scheduler. Choose K generously and report it as a test bound, not a proof.

### M5. Trace validation with TLC

**Goal:** TLC checks that a Rust run is a legal behavior of the spec. Your Python
simulator already does this (`simulations/datacenter/tlc_hook.py` generates
`TraceSynodEnergy.tla`, which steps through recorded states with `SE!Next`). Reuse that format.

1. `serde` serialize each `State` as one record, using the **spec's names and values**:
   `vote`, `maxBal`, …, nodes `"n1".."n3"`, `None` → `"NULL"`, `Corrupt` → `"CORRUPT"`.
   Match the shape of a record in an existing generated `TraceSynodEnergy.tla`.
2. Either write the trace straight into a `TraceSynodEnergy.tla` (as `tlc_hook.py` does),
   or write JSON and adapt `tlc_hook.py` to read it. Check its code to see which is easier.

**✅ Checkpoint M5:**
1. A 1,000-step trace from M4 → TLC: no error.
2. **Negative test:** edit one state in the trace by hand (e.g. change a `stable` value)
   → TLC must reject it. A trace check that never fails proves nothing.

### M6. Leader election and GST

Do this only after you've applied `LEADER_ELECTION.md` to the `.tla` and re-run TLC.

- Fields: `leader: Option<Node>`, `proposal: Option<Value>`, later `gst: bool`.
- `BecomeLeader(n)`: loop over `mask in 0..(1 << N)`. Keep masks that contain `n`, have
  ≥ quorum members and have all members powered. `Seen(Q)` = the set of `Some` votes of those members.
  Successors = one per allowed `v`. Mind the generated count: TLC produces one successor
  per **(Q, v)** pair, not per distinct result.
- `EnergyStep` Low→Off also clears `leader`/`proposal` when `leader == Some(n)`.
- New invariants: `leader_powered`, `leader_has_proposal`.

**✅ Checkpoint M6:** your explorer matches **your** TLC run of the updated spec. The guide
expects 307,778 distinct (Part A) and 615,556 (Part B), but trust your own TLC output over
these. Re-run M4 and M5 with the new actions.

### M7. Real storage

**Goal:** `stable[n]` becomes a real file, and the Flush fault actions become fake storage backends.

```rust
pub enum Loaded { Empty, Val(Value), Corrupt } // = Stored, as read back from disk

pub trait Storage {
    fn persist(&mut self, n: Node, vote: Option<Value>) -> std::io::Result<()>;
    fn load(&self, n: Node) -> std::io::Result<Loaded>; // = LastGoodVote's input
}
```

| Backend | Implements | Spec action it stands for |
|---|---|---|
| `MemStorage` | `HashMap`/array in memory | `Flush` (perfect write) |
| `FileStorage` | record = vote + CRC32; write temp file → `sync_all()` → `rename` → fsync the directory | `Flush`, for real |
| `TornStorage` | Wraps another backend; sometimes writes garbage, so the CRC fails → `Corrupt` | `FlushCorrupt` |
| `SilentStorage` | Sometimes writes a **different valid value with a valid CRC** | `FlushSilentCorrupt` |

**The atomic persist is an assumption, not code.** Software can't run after power is
gone. The spec's Low→Off atomic write means either (a) PLP hardware finishes the
in-flight write, or (b) a different design: persist the vote **before** it becomes
visible to anyone (fsync before replying). Pick one and write it in the program's
README. The Python simulator already shows what happens when (a) is imperfect: its
`plp-lossy` runs leave the spec.

**✅ Checkpoint M7:**
1. A crash test: write records, truncate or corrupt the file at random byte offsets,
   then load → result is always `Empty`, `Corrupt` or the true last record, never a different value.
2. M4 runs with `TornStorage` → all invariants hold. With `SilentStorage` and the atomic
   persist removed → `Validity` fails, as TLC showed in M3.

### M8. Nodes as actors (leaving the shared-memory abstraction)

**Goal:** each node owns its state and talks only through messages.

Here the program **stops being a 1:1 copy of the spec**. Every spec action reads other
nodes' memory directly (`HasQuorum`, `Seen(Q)`), and real nodes can't do that:

| Spec | Becomes |
|---|---|
| `Vote(n, v)` | Node handles `Propose(v)` from the leader, persists, replies `Voted(v)` |
| `Decide` | A learner counts `Voted` replies and decides on a quorum |
| `BecomeLeader`'s `Seen(Q)` | `Prepare` / `Promise(vote)` messages: Paxos Phase 1 |
| Energy events | Simulator delivers `PowerLow` / `PowerLost` / `PowerRestored` to a node |

Recommended order:
1. **Write a message-passing TLA+ spec first** (with explicit `msgs` and lost/duplicated
   messages), and model check it. That's the spec this milestone implements, and trace
   validation needs it. The current spec can't describe stale `Promise` replies.
2. Build a **deterministic single-threaded event loop**: a seeded RNG decides which queued
   message is delivered next. That gives you reproducible concurrency bugs, the way
   FoundationDB-style simulation testing does. Add threads/channels only after it works.
3. Project each node's state back to spec variables and run M5 on it.

**✅ Checkpoint M8:** M4-style runs (with message loss, reordering and power events) show no
invariant violations, and traces validate against the message-passing spec.

### M9. Real network (optional)

Use `tokio` with TCP, serialize messages with `serde`, log with `tracing`, and run 3 processes. Keep the M8 event
loop as the main test harness: real networks are too slow and random to find rare bugs.

---

## 5. Who enforces each property

| Property | Enforcement in the program | Evidence |
|---|---|---|
| `TypeOK` | Rust types (+ a check for `max_bal ≤ 1`) | Compiler; `debug_assert!` |
| `SafetyInv`, `AgreementInv` | Protocol logic (quorum intersection + atomic persist) | M3 exhaustive at N=3; M4 every step; production: learner alarms on conflicting decisions |
| `Validity` | CRC on every stored record | Ghost `true_vote` in the harness only; M7 fault backends |
| Atomic persist on Low→Off | **External guarantee** (PLP hardware), or persist-before-reply | M7 crash tests; documented assumption |
| `LeaderPowered`, `LeaderHasProposal` (M6) | Leader steps down / state cleared on power loss | M3/M4 checks |
| `Termination` | Only under GST (environment assumption) | M4 bounded liveness, not a proof |

Be careful with the labels. Matching state counts and passing trace checks are
**evidence** that the Rust core behaves like the spec for the configured constants.
They don't establish that a deployed system does.

---

## 6. Common pitfalls

- **Putting `energy`/`regime` in the node.** They're the environment. Nodes get events.
- **Letting behavior read `true_vote`.** It's a ghost. If a node's logic uses it, `Validity` becomes meaningless.
- **`HashMap` iteration in the simulator or trace export.** It's non-deterministic. Use arrays, `Vec` or `BTreeMap`.
- **Debug builds for the explorer.** Always use `--release`.
- **Async too early.** Nothing before M9 needs `tokio`.
- **Changing the Rust code without the spec** (or the reverse). Every behavior change goes
  into the `.tla` first, then TLC, then Rust, then the explorer count must match again.

## 7. Order of work (checklist)

- [ ] M0 toy: 18 / 36 distinct
- [ ] M1 types + invariants, tests on hand-built states
- [ ] M2 actions, one test per guard
- [ ] M3 explorer: **59,778 distinct / 689,994 generated / depth 16**; mutation test fails as expected
- [ ] M4 seeded simulator: replayable, 0 violations; mutation is found
- [ ] M5 TLC accepts Rust traces, rejects a tampered one
- [ ] M6 apply `LEADER_ELECTION.md` to the spec → TLC → Rust; counts match
- [ ] M7 `Storage` trait, file + CRC, fault backends, crash test
- [ ] M8 message-passing spec first, then actors on a deterministic event loop
- [ ] M9 (optional) tokio + TCP
