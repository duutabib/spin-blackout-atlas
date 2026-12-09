---------------------------- MODULE SynodEnergy ----------------------------

(*
    This module models a simplified Synod (Paxos) protocol with energy states
    Energy can drop from High -> Low -> Off. When a node goes off, it suffers amnesia:
    It forgets its vote and its ballot number (maxBal). This can cause safety violations
    (two different values being decided).

    The goal is to find a TLC counterexample that shoes how energy-driveb amnesia breaks
    the safety property (Agreement).
*)

EXTENDS Integers, FiniteSets, TLC

(*
    EXTENDS brings in all the definitions...
    Integers: provides arithmetic operators.
    FiniteSets: provides Cardinality(set) to count elements.
    TLC: provides TLC-specific operators (e.g., for model checking).
*)

CONSTANTS Node, Value, NULL, High, Low, Off
(*
    CONSTANTS Defines constant vars for the model...
    Node: set of process identifiers, e.g., {n1, n2, n3}
    Value: set of possible  client values, e.g., {a, b}
    EnergyLevel: set of energy states, e.g., {"High", "Low", "Off"}
*)


(*
    We fix the energy levels go there three settings/strings, The ASSUME statement
    tells TLC that this must hold for any valid instance.
*)

VARIABLES
    vote,       \* node ->  value or NULL (which value node voted for)
    maxBal,     \* node -> ballot number (only or 1 for simplicity)
    energy,     \* node -> EnergyLevel
    chosenHist  \* boolean (*the set of chosen values*)
    

vars == <<vote, maxBal, energy, chosenHist>>


(*
    Init defines the initial state.
    - vote  is a function from Node to NULL
    - maxBal is all zero
    - energy starts at "High" for every node.
    - no decision has been made.
    The /\ symbol is conjunction (logical AND). Used when multiple
    conditions hold.
*)


Init ==
    /\ vote  = [n \in  Node |-> NULL]
    /\ maxBal = [n \in Node |-> 0]
    /\ energy = [n \in Node |-> High]
    /\ chosenHist = {}
   


\* voting action {ballot 1}
Vote(n, v) ==
    /\ energy[n] # Off
    /\ vote[n] = NULL
    /\ vote' =  [vote EXCEPT ![n] = v]
    /\ maxBal' = [maxBal EXCEPT ![n] = maxBal[n] + 1]
    /\ chosenHist' = chosenHist \cup
        {w \in Value: Cardinality({m \in Node : (vote')[m] = w}) >=2}
    /\ UNCHANGED energy


\* Crash when any value has 2 votes
Crash(n) ==
    /\ energy[n] # Off
    /\ energy' = [energy EXCEPT ![n] = Off]
    /\ vote' = [ vote EXCEPT ![n] = NULL]  \* amnesia
    /\ maxBal' = [maxBal EXCEPT ![n]=0]
    /\ UNCHANGED chosenHist

\* Recover
Recover(n) ==
    /\ energy[n] = Off
    /\ energy' = [energy EXCEPT ![n] = High]
    /\ UNCHANGED <<vote, maxBal, chosenHist>>

Next ==
    \/ \E n \in Node, v \in Value: Vote(n, v)
    \/ \E n \in Node : Crash(n)
    \/ \E n \in Node : Recover(n)


Spec == Init /\ [][Next]_vars

SafetyInv == Cardinality(chosenHist) <= 1

=============================================================================
\* Modification History
\* Last modified Tue May 26 12:15:59 BST 2026 by duuta
\* Created Tue May 19 15:16:41 BST 2026 by duuta
