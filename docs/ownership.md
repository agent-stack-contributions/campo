# Initiative ownership for autonomous discovery

Autonomous discovery needs a boundary that doesn't trust an assignee or unassigned
ticket. Campo lets operators describe team remits, repos, projects, goals, and skips
together without a ticket list.

## Configure the policy

Put this block under `routing.ownership` in sandbox YAML. Routing and delivery use
`ownership.team` as the claiming team. A ticket's `pool:` label or delivery
`reviewer_pool` picks who can do the work. Those roles don't prove ownership.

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
        repositories: [example/repo]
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

Put the same block at the top of GitHub intake YAML. Set `ownership.team` to the team
that may claim the repo's issues. The intake `repository` field supplies repo ownership.
Without a claiming team, routing and delivery return `uncertain` instead of treating a
pool name as a team.

`remits` name jobs or areas. `repositories` use `owner/name`. `projects` and
`initiatives` use stable IDs or slugs. `agent_ids` maps a team's agents for handoffs.
`operator_ids` marks people or agents whose assignment doesn't prove ownership. All
lists are optional except `teams`. Campo rejects an empty or bad policy instead of
turning off the boundary.

## Checks and verdicts

At routing, backfill, delivery, and GitHub intake, Campo looks at:

- the parent goal and active linked work, including another team's claim;
- repo, project, initiative, remit, and explicit team fields;
- text markers and named initiatives or remits in prose, kept weak as
  `contextual_evidence` even on parent and linked rows; and
- the assignee, including an operator, as a hint and not as proof.

An excluded project always skips the item. Another team's strong signal skips the item
even if a direct assignee belongs to the current team. All other mixed signals across
teams return `uncertain`. Missing linked data, including hitting the 32-level parent
limit, turns `allow` into `uncertain` with `ownership_evidence_unavailable`. No usable
signal returns `uncertain`. An operator assignee alone never returns `allow`. Closed
linked work and its parents don't count. Active linked work does.

Skipped and uncertain items get no assignment, edit, comment, wait, or escalation.
`Decision.private()` prints a short log line with IDs and reasons. It doesn't copy
ticket text.

Routing, backfill, and delivery re-read the full issue before checking ownership because
list rows can omit linked work. Delivery checks the pull request and its existing
tracker one at a time so empty tracker labels can't hide a pull label. Routing checks
again after picking an agent in case another team claimed the item meanwhile.

## GitHub intake

The intake filter runs the policy after its approval checks and before it creates or
updates a Paperclip task. Skips print `ownership_excluded` or `ownership_uncertain` to
the private log and don't create a task.

See
[the routing configuration](../docs/configuration.md#routing-pools-and-standby-members)
and [GitHub intake](github-intake.md) for the surrounding setup.
