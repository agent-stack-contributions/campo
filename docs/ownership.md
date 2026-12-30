# Initiative ownership for autonomous discovery

> **Status (Slice 1 of 2):** This change adds the standalone `control_plane.ownership`
> package. Routing, delivery, and GitHub intake don't use it yet, so Campo isn't
> enforcing this policy until Slice 2 lands.

Autonomous discovery needs a boundary that doesn't trust an assignee or unassigned
ticket. The `control_plane.ownership` package lets callers check team remits, repos,
projects, goals, and skips together. It doesn't need a ticket list.

## Planned config (active in Slice 2)

Once Slice 2 connects routing, delivery, and GitHub intake, operators put this block
under `routing.ownership` in sandbox YAML. They put the same block at the top of GitHub
intake YAML.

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

`remits` name jobs or areas. `repositories` use `owner/name`. `projects` and
`initiatives` use stable IDs or slugs. `agent_ids` maps a team's agents for handoffs.
`operator_ids` marks people or agents whose assignment doesn't prove ownership. All
lists are optional except `teams`. `control_plane.ownership.parse` rejects an empty or
bad policy instead of turning off the boundary.

## Checks and verdicts

`control_plane.ownership.evaluate` and `control_plane.ownership.check` look at:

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

`Decision.private()` prints a short log line with IDs and reasons. It doesn't copy
ticket text.

## Planned wiring (Slice 2)

Slice 2 connects `control_plane.ownership` to `control_plane/routing/`,
`control_plane/delivery/`, `control_plane/intake/github_sync.py`, and
`control_plane/sandbox/settings.py`. It updates operator docs once those paths enforce
the policy.

See
[the routing configuration](../docs/configuration.md#routing-pools-and-standby-members)
and [GitHub intake](github-intake.md) for the surrounding setup.
