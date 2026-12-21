----------------------------- MODULE SynodEnergySpec -----------------------------
(*
    This module models a simplified Synod (Paxos-style) voting protocol with
    energy states. Energy can drop from High -> Low -> Off. When a node goes
    Off, it suffers amnesia: it forgets its vote and its ballot number
    (maxBal). This can cause safety violations (two different values both
    reaching quorum).

    The goal is to let TLC find a counterexample showing how energy-driven
    amnesia breaks the safety property (Agreement).

    SCOPE / ABSTRACTION NOTE:
    This is deliberately a shared-memory abstraction, not a message-passing
    one: every action reads other nodes' vote/maxBal directly. Real Paxos
    safety arguments rest on explicit Prepare/Promise messages and ballot
    comparison across nodes; here maxBal only gates "has this node already
    voted" for a single round. That's an intentional simplification to
    isolate the amnesia hazard, not a full Paxos model.

    CORRECTIONS APPLIED (from the original draft):
      - Fixed parse errors: undefined `Quorum` body, unquoted `High`,
        `decidec`/`False` (TLA+ booleans are TRUE/FALSE), missing comma and
        `enery` typo in an UNCHANGED tuple, `UNCHANGED <<...>>` placeholder,
        unbounded set comprehension and mismatched parens in SafetyInv.
      - Fixed `vars`: was missing `stable` and referenced an undefined
        `regimes` (typo for `regime`).
      - Every action now explicitly lists ALL variables it does not change.
        Previously `regime` and `stable` were left out of most actions'
        UNCHANGED clauses, which does not mean "unchanged" in TLA+ - an
        unmentioned primed variable is left completely unconstrained, so
        TLC could "explain" a violation via an arbitrary jump in `regime`
        or `stable` that had nothing to do with the amnesia scenario.
      - Fixed the SF_vars(Vote(n, v)) fairness clause: asserting strong
        fairness on Vote(n, v) separately for every v is unsatisfiable
        once |Value| >= 2, because Vote(n, v1) and Vote(n, v2) are
        simultaneously enabled and mutually exclusive (voting for one
        permanently disables the other). Changed to strong fairness on
        "node n eventually votes for something".
      - Initialized `stable` in Init (it's a declared variable and every
        variable needs a value in every initial state).
      - Rewrote SafetyInv to reuse HasQuorum instead of re-deriving
        cardinality/quorum logic by hand with a stray hardcoded `2`.
      - Added TypeOK, the standard first invariant to check with TLC.
      - Flush/stable are now wired into Next, and EnergyUp restores vote
        from stable on recovery from Off (see notes above Flush and
        EnergyUp). This is the candidate mitigation: flush the vote to
        stable storage while still powered at Low, and use it to recover
        instead of leaving the vote as NULL after amnesia.
      - TLC confirmed (see run log) that this mitigation does NOT close the
        gap by itself: AgreementInv still fails, because Flush is optional
        and a node can go Low -> Off without ever taking it.

    FAULT MODEL EXTENSION (fallible stable storage):
    Real unreliable-power deployments (abrupt, adversarial power loss - e.g.
    battery theft, not a graceful discharge curve) don't just risk "the
    flush never happened," they risk "the flush was attempted and the write
    was torn/corrupted." `FlushCorrupt` models that second outcome: stable[n]
    becomes the distinguished value `CORRUPT` instead of the intended vote.
    Recovery treats `CORRUPT` as fail-safe data loss (falls back to NULL,
    same as never having flushed at all) rather than trusting the garbled
    bytes as a real vote - that models a checksummed storage layer (the
    real-world baseline: Raft/etcd/ZooKeeper CRC every persisted record).
    This is deliberately the SAFE variant: it should not introduce any new
    violation beyond the one amnesia already causes, only demonstrate that
    checksumming alone doesn't fix that violation either. The harsher,
    NOT-modeled-here variant is undetected corruption, where CORRUPT could
    decode as a legitimate-looking Value and let a node "invent" a vote no
    client ever cast - that would need a Validity property (decided value
    must have actually been proposed) in addition to Agreement to catch.

    TWO FOLLOW-UP EXTENSIONS (both pursued below):
      (1) ATOMIC PERSIST-ON-CRASH: EnergyStep's Low -> Off branch now writes
          stable[n] := vote[n] in the SAME action that wipes vote/maxBal,
          instead of relying on the separate, optional Flush. This closes
          the scheduling race the earlier mitigation couldn't. It models a
          power-loss-protected write path (e.g. a supercapacitor-backed
          controller that guarantees the in-flight write completes even
          after main power is cut) - deliberately assumed perfect here, to
          isolate "was the write attempted in time" from "was the write
          itself reliable" (that second question is what FlushCorrupt /
          FlushSilentCorrupt still probe, on the separate voluntary path).
      (2) UNDETECTED CORRUPTION + Validity: FlushSilentCorrupt models a torn
          write with no checksum protection, landing as an arbitrary OTHER
          member of Value rather than as detectable garbage - indistinguish-
          able from a real flush. A ghost variable, trueVote, records what a
          node actually, honestly voted via Vote (never touched by any other
          action) so the Validity invariant can ask a question AgreementInv
          cannot: does this node's current vote match something it really
          cast, or did storage fabricate it?
*)

EXTENDS Integers, FiniteSets, TLC

(*
    EXTENDS brings in definitions from the standard modules:
    Integers:   arithmetic operators.
    FiniteSets: Cardinality(set) to count elements.
    TLC:        TLC-specific operators (e.g., for model checking).
*)

CONSTANTS Node, Value, NULL, CORRUPT, EnergyLevel
(*
    Node:        set of process identifiers, e.g., {n1, n2, n3}
    Value:       set of possible client values, e.g., {v1, v2}
    NULL:        distinguished "no value yet" marker
    CORRUPT:     distinguished "stable storage returned unreadable garbage"
                 marker - what a checksum-protected persist detects when a
                 flush was torn by an abrupt power loss
    EnergyLevel: set of energy states, e.g., {"High", "Low", "Off"}
*)

ASSUME EnergyLevel = {"High", "Low", "Off"}
(*
    Fixes the energy levels to these three strings. ASSUME tells TLC this
    must hold for any valid instantiation of the constant.
*)

ASSUME CORRUPT # NULL /\ CORRUPT \notin Value
(*
    CORRUPT must be distinguishable from NULL and from every real value -
    otherwise a corrupted flush could be silently mistaken for a valid
    vote or for "never flushed," which would hide the fault instead of
    modeling it.
*)

VARIABLES
    vote,          \* node -> value or NULL (which value the node voted for)
    maxBal,        \* node -> ballot number (only 0 or 1, for simplicity)
    energy,        \* node -> EnergyLevel
    decided,       \* boolean: has any value been decided
    decisionVal,   \* the decided value, once decided
    regime,        \* global environment condition: "Good" (grid up) or "Bad"
    stable,        \* node -> last flushed vote (NULL until flushed)
    trueVote,      \* GHOST/spec-only: node -> the value it actually, honestly
                   \* last voted for via Vote. Never touched by any other
                   \* action - not part of the real system, exists only so
                   \* Validity can check vote[n] against ground truth.
    leader,        \* current leader, or NULL
    proposal,      \* the value the leader wants decided, or NULL
    gst            \* TRUE once the environment has stabilised (GST)

vars == <<vote, maxBal, energy, decided, decisionVal, regime, stable, trueVote, leader, proposal, gst>>

Regimes == {"Good", "Bad"}

Quorum == (Cardinality(Node) \div 2) + 1
    \* Majority of Node. For |Node| = 3 this is 2.

TypeOK ==
    /\ vote \in [Node -> Value \cup {NULL}]
    /\ maxBal \in [Node -> {0, 1}]
    /\ energy \in [Node -> EnergyLevel]
    /\ decided \in BOOLEAN
    /\ gst \in BOOLEAN
    /\ decisionVal \in Value \cup {NULL}
    /\ regime \in Regimes
    /\ stable \in [Node -> Value \cup {NULL, CORRUPT}]
    /\ trueVote \in [Node -> Value \cup {NULL}]
    /\ leader  \in Node  \cup {NULL}
    /\ proposal  \in Value  \cup {NULL}

(*
    Init defines the initial state.
    - vote is NULL for every node (no one has voted).
    - maxBal is 0 for every node.
    - energy starts at "High" for every node.
    - no decision has been made, no vote has been flushed.
    - regime starts "Bad": the grid starts down, so recovery (EnergyUp) is
      only possible after the environment first enters "Good".
*)
Init ==
    /\ vote        = [n \in Node |-> NULL]
    /\ maxBal      = [n \in Node |-> 0]
    /\ energy      = [n \in Node |-> "High"]
    /\ decided     = FALSE
    /\ gst 	   = FALSE
    /\ decisionVal = NULL
    /\ regime      = "Bad"
    /\ stable      = [n \in Node |-> NULL]
    /\ trueVote    = [n \in Node |-> NULL]
    /\ leader      = NULL
    /\ proposal    = NULL

Powered(n) == energy[n] # "Off"

\* Voting action (single round: ballot 1).
Vote(n, v) ==
    /\ Powered(n)
    /\ maxBal[n] = 0
    /\ vote[n] = NULL
    /\ vote' = [vote EXCEPT ![n] = v]
    /\ maxBal' = [maxBal EXCEPT ![n] = 1]
    /\ trueVote' = [trueVote EXCEPT ![n] = v]
    /\ leader # NULL
    /\ v = proposal
    /\ UNCHANGED <<energy, decided, decisionVal, regime, stable, leader, proposal, gst>>

HasQuorum(v) == Cardinality({n \in Node : vote[n] = v}) >= Quorum

\* Decide when some value has a quorum of votes.
Decide ==
    /\ decided = FALSE
    /\ \E v \in Value : HasQuorum(v)
    /\ decisionVal' = CHOOSE v \in Value : HasQuorum(v)
    /\ decided' = TRUE
    /\ UNCHANGED <<vote, maxBal, energy, regime, stable, trueVote, leader, proposal, gst>>

\* Energy down. Going to "Off" causes amnesia: vote and maxBal are forgotten
\* from the live registers - but the transition now ATOMICALLY persists the
\* current vote to stable in the same step, before wiping it. There is no
\* separate scheduling step where a corrupt/laggard scheduler could pick
\* something else instead: this write and the crash are one indivisible
\* TLA+ action. That's what closes the race the standalone Flush could not.
EnergyStep(n) ==
    /\ regime = "Bad"
    /\ energy[n] # "Off"
    /\ energy' = [energy EXCEPT ![n] =
                    IF energy[n] = "High" THEN "Low" ELSE "Off"]
    /\ IF energy'[n] = "Off"
       THEN /\ stable' = [stable EXCEPT ![n] = vote[n]]
            /\ vote' = [vote EXCEPT ![n] = NULL]
            /\ maxBal' = [maxBal EXCEPT ![n] = 0]
       ELSE UNCHANGED <<vote, maxBal, stable>>
    /\ IF energy'[n] = "Off" /\ leader = n
    	THEN /\ leader' = NULL
	     /\ proposal' = NULL
	ELSE UNCHANGED <<leader, proposal>>
    /\ UNCHANGED <<decided, decisionVal, regime, trueVote, gst>>

\* The vote actually recoverable from stable storage: a corrupted record is
\* never trusted as a real vote - it fails safe to NULL, same as no flush
\* having happened at all.
LastGoodVote(n) == IF stable[n] = CORRUPT THEN NULL ELSE stable[n]

\* Energy up. Candidate mitigation: recovering from "Off" restores vote and
\* maxBal from LastGoodVote(n) instead of leaving them at NULL/0. If the node
\* never flushed, or its flush was corrupted (stable[n] = CORRUPT), this is a
\* no-op and the amnesia is unmitigated for that recovery. Recovering from
\* "Low" to "High" never lost vote/maxBal in the first place, so nothing to
\* restore. Only possible while the grid is "Good".
EnergyUp(n) ==
    /\ regime = "Good"
    /\ energy[n] # "High"
    /\ energy' = [energy EXCEPT ![n] =
                    IF energy[n] = "Off" THEN "Low" ELSE "High"]
    /\ IF energy[n] = "Off"
       THEN /\ vote' = [vote EXCEPT ![n] = LastGoodVote(n)]
            /\ maxBal' = [maxBal EXCEPT ![n] = IF LastGoodVote(n) = NULL THEN 0 ELSE 1]
       ELSE UNCHANGED <<vote, maxBal>>
    /\ UNCHANGED <<decided, decisionVal, regime, stable, trueVote, leader, proposal, gst>>

EnterGood ==
    /\ regime = "Bad"
    /\ regime' = "Good"
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, stable, trueVote, leader, proposal, gst>>

EnterBad ==
    /\ regime = "Good"
    /\ regime' = "Bad"
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, stable, trueVote, leader, proposal, gst>>

(*
    Flush: while a node still has power at "Low", it can persist its current
    vote to stable storage. This is nondeterministic and NOT mandatory - a
    node can go straight from "Low" to "Off" (via EnergyStep) without ever
    flushing, in which case EnergyUp's restore is a no-op and the amnesia is
    unmitigated. Whether that race is actually closed by the SF_vars(Flush)
    fairness clause below, or whether TLC can still find a counterexample
    through it, is exactly the question to check with TLC.
*)
Flush(n) ==
    /\ energy[n] = "Low"
    /\ stable' = [stable EXCEPT ![n] = vote[n]]
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, regime, trueVote, leader, proposal, gst>>

(*
    FlushCorrupt: the same attempt as Flush, but the persist is torn by an
    abrupt power loss mid-write and lands as DETECTABLE garbage (CORRUPT)
    instead of the intended vote - a checksum catches it, so recovery
    (LastGoodVote) safely treats it as data loss. Modeled as a second
    possible outcome of "try to persist while Low," not tied to any
    particular EnergyStep - a real flash write can be corrupted by an
    unstable supply even when the node doesn't go fully Off on this step.
    No fairness is placed on this action: it's a possible bad outcome to
    search for, never something the spec should require.
*)
FlushCorrupt(n) ==
    /\ energy[n] = "Low"
    /\ stable' = [stable EXCEPT ![n] = CORRUPT]
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, regime, trueVote, leader, proposal, gst>>

(*
    FlushSilentCorrupt: the harsher fault. No checksum protects this write,
    so a torn write can land as an arbitrary OTHER member of Value instead
    of the real vote - indistinguishable from a genuine Flush. Recovery has
    no way to tell (LastGoodVote only recognizes the literal CORRUPT
    sentinel), so a node can come back believing it voted for something it
    never actually voted for via Vote. trueVote (ground truth, untouched
    here) is what lets Validity notice this after the fact.
*)
FlushSilentCorrupt(n) ==
    /\ energy[n] = "Low"
    /\ \E v2 \in Value :
         stable' = [stable EXCEPT ![n] = v2]
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, regime, trueVote, leader, proposal, gst>>

(*
*)

Seen(Q) == {vote[m] : m \in Q} \ {NULL}

BecomeLeader(n) ==
	/\ leader = NULL
	/\ Powered(n)
	/\ \E Q \in SUBSET Node :       \* TLC tries every Q
		/\ n \in Q
		/\ Cardinality(Q) >= Quorum  	\* Q is a majority
		/\ \A m \in Q: Powered(m) 	\* every member of Q is powered
		/\ \E v \in Value:
			/\ (Seen(Q) # {} => v \in Seen(Q))			\* phase-1 rule
			/\ proposal'= v 	\* phase-1 rule
	/\ leader' = n 
	/\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, regime, stable, trueVote, gst>>

(*
*)

ReachGST ==
    /\ ~gst 	\* only once
    /\ gst' =TRUE
    /\ UNCHANGED <<vote, maxBal, energy, decided, decisionVal, regime, stable, trueVote, leader, proposal>>


Next ==
    \/ (\E n \in Node, v \in Value : Vote(n, v))
    \/ Decide
    \/ (\E n \in Node: BecomeLeader(n))
    \/ (\E n \in Node : EnergyStep(n))
    \/ (\E n \in Node : EnergyUp(n))
    \/ (\E n \in Node : Flush(n))
    \/ (\E n \in Node : FlushCorrupt(n))
    \/ (\E n \in Node : FlushSilentCorrupt(n))
    \/ EnterGood
    \/ EnterBad
    \/ ReachGST

(*
*)
(*
    NOTE on WF_vars(EnterGood): this guarantees EnterGood eventually fires
    if it stays continuously enabled (i.e., the system doesn't stay in Bad
    forever). It does NOT force `regime` to keep alternating - "stay Good
    forever after the first flip" is a legal fair behavior. If alternation
    itself needs to be guaranteed, EnterBad needs its own fairness too;
    that's not required for the current amnesia-vs-safety question.
*)

Fairness ==
    /\ WF_vars(ReachGST)                       \* the env eventually stabilizes
    /\ WF_vars(EnterGood)                       \* grid recovers if stuck in Bad
    /\ SF_vars(Decide)                          \* a formed quorum eventually decides
    /\ SF_vars(\E n \in Node: BecomeLeader(n))   \* a node eventually leads
    /\ \A n \in Node : SF_vars(EnergyUp(n))     \* powered-down nodes eventually recover (in Good)
    /\ \A n \in Node : SF_vars(\E v \in Value : Vote(n, v)) \* a powered, unvoted node eventually votes for something
    /\ \A n \in Node : SF_vars(Flush(n))                    \* a node at Low eventually flushes its vote
    \* NOTE: SF_vars(Flush(n)) only forces Flush to fire if it stays enabled
    \* infinitely often/continuously - it does NOT prevent EnergyStep(n) from
    \* firing instead during the single step where Flush first becomes
    \* enabled. So this fairness clause narrows the race but may not close
    \* it; TLC is the way to find out, not this comment.

Spec == Init /\ [][Next]_vars /\ Fairness

Termination == <>decided

\* Safety: no two different values ever simultaneously hold a quorum of votes.
SafetyInv ==
    ~(\E v1, v2 \in Value : v1 # v2 /\ HasQuorum(v1) /\ HasQuorum(v2))

\* Agreement: once decided, no other value may ever reach quorum.
\* (Deliberately does NOT require HasQuorum(decisionVal) to keep holding
\* forever - amnesia is expected to erase the deciding quorum's votes over
\* time; that alone is not a safety violation, only a second, different
\* value reaching quorum is.)
AgreementInv ==
    decided => (\A v \in Value : HasQuorum(v) => v = decisionVal)

\* Validity: a node's current vote (if any) must match a value it actually,
\* honestly cast via Vote - never a value storage corruption fabricated.
\* This catches a class of bug AgreementInv is blind to: it only compares
\* values against each other, so it can't tell a genuine quorum from one
\* that includes a node "voting" for something it never really chose.
Validity ==
    \A n \in Node : vote[n] # NULL => vote[n] = trueVote[n]

=============================================================================
\* Modification History
\* Corrected Wed Sep 23 2026 - fixed parse errors, unconstrained-variable
\* bugs, and an unsatisfiable fairness clause; added TypeOK.
\* Created Tue May 19 12:21:22 BST 2026 by duuta
