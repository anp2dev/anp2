import Mathlib

open scoped BigOperators PowerSeries.WithPiTopology

theorem anp2_hurwitz_even_conjugation :
    ∀ (a : UnitAddCircle) (s : ℂ),
      HurwitzZeta.completedHurwitzZetaEven a ((starRingEnd ℂ) s) =
        (starRingEnd ℂ) (HurwitzZeta.completedHurwitzZetaEven a s) := by
  sorry
