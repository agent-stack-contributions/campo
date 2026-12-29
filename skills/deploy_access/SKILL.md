---
name: deploy-access
description: >-
  Find out what you may deploy and deploy it, using the deployment system's own answer.
  Use before any deployment.
---

# Deployment access

Don't work from a remembered list of services. Ask each time:

```bash
./campo deploy-access list --environment <namespace> --kubeconfig <your file>
```

Then `check` or `deploy` one target. [Deployment access](../../docs/deploy-access.md)
explains the answers.

## Rules

- Permission isn't a release decision. Deploy when your team has decided to, and name
  that decision in `--release-decision`.
- Use your own identity. Don't look for or borrow another kubeconfig or token.
- Don't run a deploy or a job to find out whether you may. Use `check`.
- Don't deploy while the Paperclip task or the release is on hold. The command can't see
  that hold, so check it yourself.
- Don't lift a hold, such as a paused rollout. Ask the person who set it.
- Don't work around a `denied` or `unknown` answer. Put the `missing` permission (if the
  report names one), the provider's words and any receipt path in your task, not in a
  public issue or pull request. Then carry on with unrelated work.
- After an `unconfirmed` deploy, read the target before trying again.
