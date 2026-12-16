# Sample decision record: moving from baseline to experiment two

This walkthrough shows how an autonomous research team moves past its first working
result without waiting for the owner to suggest the next question.

## Context

- **Baseline (Hour 1):** A fast heuristic passed every format and constraint check and
  logged a reproducible score of `0.61` in MLflow.
- **Reassessment prompt (Hour 1.5):** The scheduled lead reassessment asked: _"What is
  the strongest remaining alternative, and what evidence would change our decision?"_

## Independent proposals

- **Data scientist proposal:** Tune re-ranking weights on the top-10 candidates produced
  by the baseline retriever.
- **Challenger proposal:** Audit 50 error cases first to check whether the best items
  appear in the top-10 candidate pool at all.

## Pre-run coverage check (avoiding an underpowered pilot)

Before launching a costly model-based re-ranker across the whole dataset, the data
scientist checked eligibility on a 50-case sample:

- Only 4 of 50 cases qualified for the new re-ranker (below the team's minimum of 10
  affected cases).
- Meanwhile, the challenger's error audit showed that in 14 of 50 cases, a stronger
  candidate sat outside the initial top-10 pool.

## Decision

1. **Defer** the top-10 re-ranker pilot and record the negative coverage result in the
   vault (`run_id: mlflow-run-004`).
2. **Approve** Experiment 2: widen candidate generation using a second retrieval signal
   sourced by the public researcher in `/opt/files/staging`, log the run in MLflow, and
   have the independent evaluator verify the gain on the reserved holdout split.
3. **Keep** the `0.61` baseline artifact untouched until Experiment 2 beats it on the
   independent holdout check.
