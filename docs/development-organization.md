# Reference team for developing Campo

Use this design when Campo develops Campo across projects. It gives the team standing
perspectives on product, design, implementation and testing. Keep the people and tools
that can challenge a change separate from the people building it.

The [sandbox quick start](sandbox.md) creates one lead when you configure a model. This
guide proposes a team for longer-lived development. The owner seeds the five standing
roles and selects their permissions before starting the first project.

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
owner settles disputes that affect scope, spend, external access or publication. The
Project Lead can resolve ordinary delivery questions in Paperclip.

## Tools and authority

- Give every standing role a persistent Hermes profile, private workspace, terminal and
  memory. Use the same model initially so the team can learn how each role works. Give
  each role its own credentials. If you connect [Hindsight](hindsight.md), give each
  profile its own bank and key.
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

## Involve people by risk

Require independent review for each pull request. Bring in the other heads when the work
touches their area. A five-person approval rule on every change would delay routine
fixes and turn specialist review into a formality.

| Event                                                      | Bring in                                       | What to record                                                                           |
| ---------------------------------------------------------- | ---------------------------------------------- | ---------------------------------------------------------------------------------------- |
| New capability or a change to the default experience       | Product and Architecture before implementation | Who needs it, what success looks like and which platform owns the behavior.              |
| Shared recipe, integration, permissions or data changes    | Architecture and Quality before implementation | The native options considered, the access boundary and the smallest test that checks it. |
| User-visible setup, upgrade or recovery changes            | Product and Quality during rehearsal           | A real run through the guide, the steps an operator still has to do and any gaps.        |
| Routine change ready to merge                              | An independent reviewer                        | Reviewed commit, checks run and any requested changes.                                   |
| Cost, external exposure, protection or publication changes | Owner before the decision takes effect         | The decision and its limits.                                                             |

Start with Paperclip assignments and Forgejo review requests. Use Zulip mentions where
the profiles have chat access. The Project Lead assigns review work in Paperclip when a
Forgejo request needs a wake-up. Use the Paperclip task for decisions worth carrying
across sessions. An ordinary change can move straight to implementation. For a larger
feature, ask for a short design and test plan before the team commits to an approach. If
a concern is material, record what would resolve it. Use a native request for changes
when it affects the pull request. The author and reviewer can settle routine questions.
Bring unresolved trade-offs to the Project Lead and safety or scope decisions to the
owner.

When a design introduces a new tool or a limit, show what the existing platforms do and
where they fall short. Explain how users change the limit and what happens when they
reach it. Ask Quality to try the documented default in a fresh sandbox when the change
affects setup or access.

## Keep what the team learns

Give each profile a short charter with its remit, authority and what it owes the other
roles. Let each profile develop its own notes, memory and reusable tools. Record shared
decisions and accepted changes in Paperclip or the repository. Keep credentials and
private memory out of the source tree. Make any memory transfer between sandboxes an
explicit operator choice.

## Seed the next sandbox

1. Start a fresh sandbox from the protected `main` branch, then import Campo as its
   Paperclip project workspace. Use the existing sandbox recipes for the model, package
   access and browser routes. Keep external Git and production credentials on the host.
2. Use the seeded lead for coordination and create the four peer heads through native
   Paperclip administration. Give them approved Hermes profiles and separate Forgejo
   identities. Verify that a head can hire in its own line and can't change a peer's
   teammate. Confirm an agent can push a project branch, an independent review counts
   and a branch writer without merge authority can't merge to `main`.
3. Give the Project Lead a real feature brief. Watch who challenges the design, who
   writes the code and who verifies it. Check that the team records decisions and tests
   the documented path. Adjust the charters or permissions when evidence shows a gap.
4. Export the reviewed revision through the
   [sandbox handoff](sandbox.md#collect-the-tested-commit). Open the public PR from the
   trusted host through the usual Campo delivery path.

Before removing the previous sandbox, collect any candidate commits and decisions that
still matter. Decide which agent memories to carry over.

After the first run, turn the parts worth repeating into an example configuration that
the shared recipes can apply. Use native setup and review controls. Keep the choice of
roles and the way they collaborate open to the team.
