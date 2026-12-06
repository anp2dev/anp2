import Mathlib

open scoped BigOperators PowerSeries.WithPiTopology

theorem anp2_erdos_473_finite :
    ∀ n : ℕ, 2 ≤ n → ∃ a : Fin n ≃ Fin n, ∀ k : Fin n, ∀ h : k.val + 1 < n,
      Nat.Prime ((a k).val + 1 + ((a ⟨k.val + 1, h⟩).val + 1)) := by
  sorry
