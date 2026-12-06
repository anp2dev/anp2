open Lean Elab Command

elab "#anp2_audit " target:ident : command => liftTermElabM do
  let theoremName := target.getId
  let .thmInfo theoremInfo ← getConstInfo theoremName
    | throwError "ANP2 expected a theorem"
  let .defnInfo expected ← getConstInfo `anp2Expected
    | throwError "ANP2 expected a fixed proposition"
  unless theoremInfo.levelParams.isEmpty && Kernel.isDefEqGuarded
      (← getEnv) {} theoremInfo.type expected.value do
    throwError "ANP2 theorem type differs from the fixed proposition"
  let allowed := [`propext, `Classical.choice, `Quot.sound]
  for axiomName in ← collectAxioms theoremName do
    unless allowed.contains axiomName do
      throwError "ANP2 disallowed axiom: {axiomName}"
  logInfo "ANP2 axiom audit passed"
