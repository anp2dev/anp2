import Mathlib

open Lean Elab Term in
/-- Elaborate the submission as a single term under the fixed theorem header. -/
elab "anp2_proof_term%" : term <= expectedType => do
  let text ← IO.FS.readFile "Proof.term"
  let proof ← ofExcept (Parser.runParserCategory (← getEnv) `term text "Proof.term")
  elabTermEnsuringType proof expectedType
