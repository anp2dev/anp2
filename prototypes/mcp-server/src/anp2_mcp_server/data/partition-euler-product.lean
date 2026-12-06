import Mathlib

open scoped BigOperators PowerSeries.WithPiTopology

theorem anp2_partition_euler_product :
    HasProd
      (fun i : ℕ ↦ PowerSeries.invOfUnit
        (1 - (PowerSeries.X : PowerSeries ℤ) ^ (i + 1)) 1)
      (PowerSeries.mk (fun n : ℕ ↦ (Fintype.card (Nat.Partition n) : ℤ))) := by
  sorry
