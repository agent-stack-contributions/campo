# Initiative ownership for autonomous discovery

Autonomous discovery needs a boundary that doesn't trust an assignee or unassigned
ticket. Campo lets an operator describe team remits, repositories, projects,
initiatives, and exclusions together. The policy doesn't need a ticket allowlist.

## Configure the policy

Put the block under `routing.ownership` in sandbox YAML. Routing and delivery use
`ownership.team` as the claiming team. A ticket's `pool:` label or delivery
`reviewer_pool` selects who can do the work. These roles don't prove ownership. GitHub
intake uses the same setting.

```yaml
routing:
  enabled: true
  pools:
    engineer:
      models: [local]
      default_tier: standard
  ownership:
    team: engineer
    teams:
      engineer:
        remits: [campo-maintenance]
        repositories: [campo-team/campo]
        projects: [engineering-project-id]
        initiatives: [engineering-initiative]
        agent_ids: [engineering-agent-id]
      research:
        remits: [research-program]
        repositories: [example/research]
        projects: [research-project-id]
        initiatives: [research-program-id]
        agent_ids: [research-agent-id]
    excluded_projects: [excluded-project-id]
    operator_ids: [operator-agent-id, operator-user-id]
    signals:
      - parent_initiative
      - linked_active_work
      - repository_ownership
      - contextual_evidence
      - assignee
```

Put the same block at the top level of the GitHub intake YAML. Set `ownership.team` to
the team that may claim the repository's issues. The intake `repository` supplies
repository-ownership evidence. If you don't configure a claiming team, routing and
delivery return `uncertain` instead of assuming that a pool name is a team.

`remits` name workflows or responsibilities. `repositories` use `owner/name`. `projects`
and `initiatives` use stable identifiers or slugs. `agent_ids` maps a team's agents for
delegation evidence. `operator_ids` identifies people or agents whose assignment doesn't
prove ownership. All lists are optional except `teams`. Campo refuses an empty or
malformed policy instead of turning off the boundary.

## Evidence and decisions

At selection, delegation, and delivery dispatch, Campo considers:

- the parent initiative and linked active work, including another team's claim;
- repository, project, initiative, remit, and explicit team signals;
- contextual markers and configured initiative or remit names in the issue text; and
- the assignee, including operator assignment, as supporting evidence, not as proof.

An excluded project always skips the candidate. Another team's signal skips it unless
current-team evidence contradicts it with the same weight. Conflicting signals produce
`uncertain`. Missing related-issue evidence produces `uncertain`. No usable ownership
signal produces `uncertain`. An operator assignee by itself never produces `allow`.
Closed linked work and its ancestors don't count. Active linked work does.

Campo follows parent initiative evidence through a bounded ancestor walk of 32 levels. A
grandparent's exclusion doesn't get lost. Reaching the limit makes an otherwise allowed
decision uncertain. Campo doesn't drop the evidence.

Skipped and uncertain candidates produce no assignment, edit, publication, public
routing comment, wait, or escalation. The reason and non-text evidence identifiers go to
the private run log. The lead can move on to other candidates without contacting another
team or blocking the queue.

Routing, backfill, and delivery re-read the full issue before evaluating ownership. List
rows can omit linked work. Delivery also re-reads an existing tracker. Follow-up tasks
and cross-team referrals inherit the same exclusion. If another team claims an
initiative during selection, Campo checks the fresh issue. It rechecks ownership before
the assignment write.

Contextual text carries less weight than structured ownership metadata. It can identify
a research program. Misleading assignee metadata can hide it. Conflicting evidence
results in `uncertain`, not an implementation.

## GitHub intake

The intake filter applies the policy after its existing approval checks. It runs before
`deliver` can create or update a Paperclip task. Campo logs skips as
`ownership_excluded` or `ownership_uncertain`. Campo doesn't create a task for the
skipped issue. The existing maintainer and approval-label rules remain in force.

See
[the routing configuration](../docs/configuration.md#routing-pools-and-standby-members)
and [GitHub intake](github-intake.md) for the surrounding setup.
