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
   results in the vault so later rounds avoid repeating dead ends. When experiments ask
   the same question or use the same data, group them and record what each changed in
   the decision, what new independent evidence it added, and what customer outcome
   remains unresolved, then choose whether to continue, consolidate, switch approach,
   involve another specialty or stop.
5. **Keep final evaluation independent.** Reserve a fresh holdout split for the final
   comparison and let the evaluator reproduce the winning run from scratch.
6. **Challenge early closure.** When work goes idle before the deadline, check whether a
   material question remains and whether a useful test fits the remaining budget. Allow
   early completion when no informative experiment fits.
7. **Measure host load before deferring work.** Separate lightweight, bounded local
   checks and remote model calls from heavy local training or benchmark jobs. Run a
   small, time-bounded trial and record its elapsed time and resource pressure before
   deferring a task due to host contention.
8. **Escalate rather than repeat idle deferrals.** Do not repeat identical deferrals
   without new evidence. After a deferred attempt without new measurements, either
   select a lighter experiment or escalate to the lead or operator with a concrete
   revised plan.
9. **Check ownership before claiming work.** Before claiming, modifying, delegating, or
   publishing, check the parent initiative, linked active work, repository ownership,
   contextual evidence, and assignee against the operator's team remits and exclusions.
   Skip another team's program or an excluded project without a public explanation. If
   ownership is uncertain, leave the candidate for the lead and move on without
   contacting anyone or blocking the queue. Carry the same exclusion into follow-up
   tasks and cross-team referrals; if another team claims the work during discovery,
   stop and preserve the evidence.
