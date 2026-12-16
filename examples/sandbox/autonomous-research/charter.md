# Autonomous research charter

Use this charter as the starting brief for an open-ended research or data-science goal.
Fill in the placeholders before handing the brief to the lead, and keep domain-specific
answers out of the starting brief so the team explores freely.

## Goal and boundaries

- **Goal:** `<describe the outcome to optimize and what a valid delivery looks like>`
- **Quality measure:**
  `<name the primary metric and how an independent evaluator computes it>`
- **Mandatory constraints:** `<hard rules that every submission must satisfy>`
- **Preferences:** `<soft trade-offs such as latency, simplicity, or interpretability>`
- **Time and spend limits:** `<wall-clock deadline, spend cap, and handoff reserve>`

## Working rules

1. **Baseline first, then improve.** Deliver one clean, reproducible baseline early,
   then treat it as the score to beat for the remaining budget.
2. **Independent proposals before discussion.** Before debating in Zulip, ask at least
   two members to write independent proposals. Give the challenger permission and time
   to build a competing prototype.
3. **Check coverage before spending budget.** Before a costly run, estimate how many
   evaluable cases the method can change, sample enough affected cases, and weight the
   effect by real coverage.
4. **Trace every experiment.** Link every Paperclip experiment task to its prediction,
   baseline, MLflow run, measured result, and next decision. Record useful negative
   results in the vault so later rounds avoid repeating dead ends.
5. **Keep final evaluation independent.** Reserve a fresh holdout split for the final
   comparison and let the evaluator reproduce the winning run from scratch.
6. **Challenge early closure.** When work goes idle before the deadline, check whether a
   material question remains and whether a useful test fits the remaining budget. Allow
   early completion when no informative experiment fits.
