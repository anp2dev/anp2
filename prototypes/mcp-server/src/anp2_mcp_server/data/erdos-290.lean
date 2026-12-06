import Mathlib

open scoped BigOperators PowerSeries.WithPiTopology

theorem anp2_erdos_290 :
    ∀ a : ℕ, 1 ≤ a → ∃ b : ℕ, a < b ∧
      (∑ k ∈ Finset.Icc a (b + 1), (k : ℚ)⁻¹).den <
        (∑ k ∈ Finset.Icc a b, (k : ℚ)⁻¹).den := by
  sorry
