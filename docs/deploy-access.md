# Deployment access

`./campo deploy-access` asks the deployment system what the current workload identity
may do. You grant access there, not in role instructions, so a new service shows up
without a prompt edit.

Kubernetes is the one system supported today. An environment is a namespace and a target
is a Deployment in it. The command doesn't build images or create new Deployments.

## What the answers mean

Each answer is `allowed`, `denied` or `unknown`, with Kubernetes' own words.

| Question | What Campo asks                                                  |
| -------- | ---------------------------------------------------------------- |
| Read     | `kubectl auth can-i get` on the Deployment                       |
| Build    | Nothing. Kubernetes has no build permission, so it's `unknown`   |
| Deploy   | `kubectl auth can-i patch` on the Deployment                     |
| Release  | Nothing. The team decides each release, whatever the access says |

Seeing a target doesn't mean you may deploy it. `can-i` changes nothing, but it skips
admission webhooks, so the cluster can still refuse an `allowed` deploy.

## Use it

```bash
./campo deploy-access list --environment staging --kubeconfig ~/deployer.yaml
./campo deploy-access check --environment production --target web \
  --kubeconfig ~/deployer.yaml
./campo deploy-access deploy --environment staging --target web \
  --image web=registry.example/web:1.4.0 --release-decision TASK-12 \
  --kubeconfig ~/deployer.yaml
```

`deploy` asks again right before it acts. It stops when the answer isn't `allowed`, or
when it can't read the Deployment. To hold a release, pause the rollout with
`kubectl rollout pause deployment/web`; `deploy` then refuses that target.

`--release-decision` records where the team decided. Campo doesn't check that reference.

Each `deploy` attempt leaves a private receipt under
`~/.local/state/campo/deploy-access/receipts/` unless you pass `--receipts`.

Exit codes: `0` allowed or accepted, `3` stopped with nothing changed, `1` the deploy
failed, nothing confirms its result, or Campo couldn't write a receipt, `2` wrong
request. "Accepted" means Kubernetes took the change, not that the rollout finished.

## Set up the identity

1. Create a service account for the agent team.
2. Give it `get`, `list` and `patch` on `deployments` with a `Role` in each namespace it
   may release. Leave out `patch` where it may look but not change. To allow single
   services, list them under `resourceNames`. That limit doesn't work for `list`, so
   give `list` its own rule.
3. Put `kubectl` and that account's kubeconfig where the agent runs. Inside a pod, Campo
   uses the pod's own service account.
4. Give the agent the [deployment access skill](../skills/deploy_access/SKILL.md).

Campo ignores `KUBECONFIG` and `~/.kube/config`, which often hold an administrator
login. It can't tell what a file you name can do, so never pass an administrator's.
