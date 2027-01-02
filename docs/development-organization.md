# Reference team for developing Campo

Use this design when Campo develops Campo across projects. It gives the team standing
perspectives on product, design, implementation and testing. Keep review independent of
implementation. Start with a brief and clear grants, then let the team decide how to
deliver within them. The [Campo vision](vision.md) explains what teams could become over
time.

The [sandbox quick start](sandbox.md) creates one lead when you configure a model. Use
the [Campo development seed](../examples/sandbox/campo-development.yml) for work on
Campo over time. The owner selects the seed and its grants before starting a project.

## Standing roles

Make these five roles peers in Paperclip. The owner sets their remit and grants. The
Project Lead coordinates their work. Each head can create and manage teammates within
its own reporting line when the owner grants **Can create new agents** and enables the
reporting-line hiring policy. Start with the heads and let them hire as work calls for
it.

| Role                    | Brief                                                                                                                                                                                                                                                   |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Project Lead            | Own the brief, priorities and delivery. Keep one Paperclip task for the outcome. Ask the relevant heads to review the plan. Record decisions and ask for evidence before calling work done. Delegate implementation to Engineering.                     |
| Engineering             | Own implementation and maintenance. Break work into tasks and hire teammates as needed. Use the existing recipes and platform features. Explain any new service, wrapper or limit. Ship code, tests and docs that agree.                                |
| Architecture            | Challenge the design before implementation. Check which platform should own the behavior, how it fits the reference stack and whether it adds a second way to do the same thing. Review changes to boundaries, default behavior, upgrades and recovery. |
| Quality and Reliability | Turn acceptance criteria into tests. Review from a separate checkout and choose what to run. Check failure, retry and recovery paths where they matter. Record the commit, the checks and gaps in coverage.                                             |
| Product and Adoption    | Represent the person who installs, upgrades and uses Campo. Check whether a feature saves real work and suits both self-hosted and managed deployments. Raise questions about costs, support and licensing while the design can still change.           |

Use Architecture for security-sensitive design and Quality for its verification. Bring
in a specialist when a change needs deeper security, usability or operations review. The
Project Lead and heads make routine decisions within the brief and their grants. Bring
changes to the agreed scope or budget, changes to external access, and publication
decisions to the owner.

## Tools and authority

- Separate **identity**, **role**, and **model**: Paperclip is the single source of
  truth for staffing (`campoIdentity` and `campoRole`), while each persistent identity
  owns its Hermes profile (`profile_id`), private workspace, skills, credentials, and
  memory. If you connect [Hindsight](hindsight.md), give each profile its own bank and
  key.
- Bind models (`model_id` and reasoning effort) independently from identity and role.
  Teams can run two or more identities in a role pool for quota resilience, keep senior
  identities on frontier models, and test junior or local models on bounded tasks behind
  independent review. Keep `profile_id` and `model_id` explicit at the audit boundary on
  runs, commits, and reviews.
- Use Paperclip for tasks, reporting lines and status, Zulip for discussion, and Forgejo
  for branches and pull requests. Give agents access to the project repository through
  their own identity. Branch and review access should follow project grants. A role
  title carries no special Git permissions.
- Keep administrative and publication access outside the agent roles. Use Forgejo branch
  protection to forbid direct pushes to `main` and require a current independent
  approval. Restrict merge rights to the owner or a designated delivery identity. Keep
  review and merge credentials outside any environment running candidate code.
  [Forgejo branch protection](https://forgejo.org/docs/v17.0/user/repository/protection/)
- An agent who wrote the change can explain it and run tests. Another agent checks the
  proposed revision and records the review in Forgejo. A reviewer who writes a fix hands
  that revision to a different reviewer. Keep any existing checks in force.

The sandbox imports a private Forgejo repository with branch protection and a common
project grant. Check the actual merge and reviewer settings before relying on the
separation above. The team design requires separate identities and native settings.
Names and profile instructions alone can't enforce permissions.

## Role-pool and quota-aware routing

To avoid stalling work when one teammate hits a provider rate limit or quota cap, the
development organization can address tasks to a role pool rather than a single named
identity:

- **Address by role and tier:** Add native Paperclip labels (`pool:<role>` and optional
  `tier:junior|standard|senior`) to an unassigned `todo` ticket when any qualified pool
  member can take the work. Tickets without a single `pool:` label remain untouched as
  direct assignments, and `in_progress`, `in_review`, and `blocked` tickets are never
  reassigned.
- **Preserve identity and model provenance:** The router updates `assigneeAgentId`
  alone. It never mutates `campoModel` or sets `assigneeAdapterOverrides`, so each
  teammate's track record remains clean and comparable. Durable intent and final markers
  recover visible routing writes without an in-pass retry loop.
- **Quota-aware availability and escalation:** Campo tracks cooldowns per `quota_group`
  (derived from each pooled model's credential or explicit `quota_group` setting) from
  failed Paperclip runs, and probes keyless local endpoints at `<base>/models` before
  assignment. If no member is available, the router posts one waiting comment and
  escalates once to the Lead after `escalate_after_hours`.
- **Deterministic ranking:** The router orders eligible candidates by lowest seniority
  that meets the ticket's tier, fewest open (`todo` or `in_progress`) tickets, track
  record (the decile of the Wilson 95% lower bound of clean deliveries for the identity
  and pool, treated as neutral when any tied member has fewer than 5 samples; live
  routing keeps this key neutral until a `campo-identity-score/1` snapshot producer
  supplies scores), longest idle since last route, and then the identity slug.

## Choose who needs to weigh in

Require independent review for each pull request. Bring in the other heads when the work
touches their area. A five-person approval rule on every change would delay routine
fixes and turn specialist review into a formality.

| Event                                                                             | Bring in                                       | What to record                                                                           |
| --------------------------------------------------------------------------------- | ---------------------------------------------- | ---------------------------------------------------------------------------------------- |
| New capability or a change to the default experience                              | Product and Architecture before implementation | Who needs it, what success looks like and which platform owns the behavior.              |
| Shared recipe, integration, permissions or data changes                           | Architecture and Quality before implementation | The native options considered, the access boundary and the smallest test that checks it. |
| User-visible setup, upgrade or recovery changes                                   | Product and Quality during rehearsal           | A real run through the guide, the steps an operator still has to do and any gaps.        |
| Routine change ready to merge                                                     | An independent reviewer                        | Reviewed commit, checks run and any requested changes.                                   |
| Changes to agreed limits, external access or protection, and decisions to publish | Owner before the decision takes effect         | The decision and its limits.                                                             |

Start with Paperclip assignments and Forgejo review requests. Use Zulip mentions where
the profiles have chat access. The Project Lead assigns review work in Paperclip when a
Forgejo request needs a wake-up. Use the Paperclip task for decisions worth carrying
across sessions. An ordinary change can move straight to implementation. For a larger
feature, ask for a short design and test plan before the team commits to an approach. If
a concern is material, record what would resolve it. Use a native request for changes
when it affects the pull request. The author and reviewer can settle routine questions.
Bring unresolved trade-offs to the Project Lead. Bring safety decisions to the owner,
along with consequential choices that need new authority or that the brief leaves
unresolved.

When a design introduces a new tool or a limit, show what the existing platforms do and
where they fall short. Explain how users change the limit and what happens when they
reach it. Ask Quality to try the documented default in a fresh sandbox when the change
affects setup or access.

## Keep what the team learns

Give each profile a short charter with its remit, authority and what it owes the other
roles. Let each profile develop its own notes, memory and reusable tools. Record shared
decisions, what led to them, and any commitments in Paperclip or the repository. This
gives new teammates a way to pick up the work and revisit earlier choices. Keep
credentials and private memory out of the source tree. Make any memory transfer between
sandboxes an explicit operator choice.

## Start the team

Copy the [Campo development seed](../examples/sandbox/campo-development.yml). For a
smaller group, use the [maintenance team seed](../examples/sandbox/maintainer-team.yml).
Set the model and port for your host. Keep site-specific settings and secret references
in your deployment copy.

```sh
mkdir -p "$HOME/.config/campo/sandboxes"
cp examples/sandbox/campo-development.yml "$HOME/.config/campo/sandboxes/work.yml"
# Edit the model name and port.
./campo sandbox apply work "$HOME/.config/campo/sandboxes/work.yml"
./campo sandbox repo add work campo . --ref HEAD
./campo sandbox credentials work
```

Set up the [private HTTPS landing page](sandbox.md#open-a-sandbox-from-another-device)
on the host before the first apply. The development sandbox inherits that setting.

In the YAML, `organization.lead_instructions` adds a charter to the standing **Campo
Agent** lead. Each entry under `organization.peers` gives a peer a stable seed `id`, a
display `name`, `instructions` and a `can_hire` setting. Omit `organization` for the
one-lead quick start. To build a product with screens, start with the
[product team](../examples/sandbox/product-team/README.md), which keeps the team in a
[package](staffing.md#load-the-team-from-a-package).

The first repository import creates the peers as top-level Paperclip agents. The managed
worker recipe provides separate Hermes stores, reporting keys and project Forgejo
access. Campo writes each charter to the role's native Hermes profile. It gives each
peer a Paperclip key with that agent's own permissions. The lead retains its existing
Zulip identity.

For these seeds, the sandbox owner starts as the sole account on the merge allowlist.
Native branch protection still requires an independent approval. You can admit a
separate delivery identity in Forgejo when you need one.

If an import stops partway through, repeat it with the same repository and commit. Campo
reuses peers from the same seed. A completed seed leaves the roster and merge rules to
the team and owner. To change the seed, use a fresh sandbox.

Give the lead a real feature brief in Paperclip. Watch who challenges the design, writes
the code and verifies it. Export the reviewed revision through the
[sandbox handoff](sandbox.md#collect-the-tested-commit) and open the public PR from the
trusted host through the usual Campo delivery path.

Before removing the previous sandbox, collect any candidate commits and decisions that
still matter. Decide which agent memories to carry over.

## Discuss a decision

The Campo development seed includes `board: true`. The first repository import connects
the four heads to the private **Campo Board** channel in Zulip, adds a Board Secretary
profile, and starts the shared governance service. Each role uses its own Zulip
identity. The board service keeps its credentials outside the profiles.

To add the board to an existing development sandbox, add `board: true` to its YAML and
apply the new Campo revision after its Paperclip runs settle. Campo keeps the seeded
roles and their data. Removing the setting or setting it to `false` stops the governance
service and retains the channel, profiles, and minutes.

Open a new topic with a brief when you want a discussion before implementing a change.
Ask the lead to bring in the heads, the secretary to record the outcome, and name any
draft or experiment that should become a Paperclip ticket. See the
[meeting commands](../components/governance/board/README.md#hold-an-ad-hoc-meeting).
