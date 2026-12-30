# Initiative ownership for autonomous discovery

> **Status (Slice 1 of 2):** Only the standalone `control_plane.ownership` module is
> present on `main` right now. No discovery path (`routing`, `delivery`, or GitHub
> intake) is wired yet, so this policy is **not enforced** until Slice 2 lands.

Autonomous discovery needs a boundary that doesn't trust an assignee or unassigned
ticket. The `control_plane.ownership` package lets callers evaluate team remits,
repositories, projects, initiatives, and exclusions together without a ticket allowlist.

## Planned configuration shape (active in Slice 2)

Once Slice 2 wires the package into routing, delivery, and GitHub intake, operators will
place the policy under `routing.ownership` in sandbox YAML (and at the top level of
GitHub intake YAML):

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

`remits` name workflows or responsibilities. `repositories` use `owner/name`. `projects`
and `initiatives` use stable identifiers or slugs. `agent_ids` maps a team's agents for
delegation evidence. `operator_ids` identifies people or agents whose assignment doesn't
prove ownership. All lists are optional except `teams`. `control_plane.ownership.parse`
refuses an empty or malformed policy instead of turning off the boundary.

## Evidence and decisions

`control_plane.ownership.evaluate` and `control_plane.ownership.check` consider:

- the parent initiative and linked active work, including another team's claim;
- repository, project, initiative, remit, and explicit team signals;
- contextual markers and configured initiative or remit names in issue text (always
  weighted as weak `contextual_evidence`, including on parent and linked issues); and
- the assignee, including operator assignment, as supporting evidence, not as proof.

An excluded project always skips the candidate. Another team's signal skips it unless
current-team evidence contradicts it with the same weight. Conflicting signals produce
`uncertain`. Missing related-issue evidence (including hitting the 32-level parent walk
limit) turns an otherwise `allow` decision into `uncertain` with
`ownership_evidence_unavailable`. No usable ownership signal produces `uncertain`. An
operator assignee by itself never produces `allow`. Closed linked work and its ancestors
don't count. Active linked work does.

`Decision.private()` formats a reason string with non-text evidence identifiers and
without copying issue text.

## Planned integration (Slice 2)

Slice 2 will wire `control_plane.ownership` into `control_plane/routing/`,
`control_plane/delivery/`, `control_plane/intake/github_sync.py`, and
`control_plane/sandbox/settings.py`, and update operator docs once those paths enforce
the policy.

See
[the routing configuration](../docs/configuration.md#routing-pools-and-standby-members)
and [GitHub intake](github-intake.md) for the surrounding setup.
