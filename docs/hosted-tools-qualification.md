# Qualify hosted project tools

Run this check on a disposable [Campo sandbox host](sandbox.md). It boots and deletes a
VM named `hosted-tools-s7`. Don't use that name for other work. Use a clean checkout of
the commit under review and install the development dependencies. Confirm that you can
run Lima and QEMU and that the host can fetch the sandbox images and pinned npm package.
Don't use production keys, data, or team budgets.

## Set up the gateways

1. Start a test brain model that the sandbox can reach. The fixture uses `local-model`
   on host port `18768`. Change the `models` section in your private copy if needed.
2. Start a dedicated LiteLLM gateway with its spending database. Follow the
   [hosted tool settings](configuration.md#hosted-tools-for-sandbox-projects). Use a
   supported stable release, enable budget reservation, and turn on
   `fail_closed_budget_enforcement`. Give the grant keys access to their own key and
   team details and to the model list.
3. On that gateway, name one priced Chat Completions route `s7-classifier`. Use a model
   that accepts `temperature: 0` and `max_tokens: 16`. Turn off caching, retries, and
   fallback for the route. Use an upstream slow enough for six requests to reach the
   gateway before the first completion. A slow test upstream with known pricing can
   check this without a provider bill, but note that choice in the evidence.
4. From the gateway's price and token estimate for the fixed request, find the highest
   cost it reserves for one request. Use that amount as `--request-max-usd`. It must be
   positive and below `0.10` USD. Create one new team with zero spend and a ceiling of
   twice that amount. Give it no other traffic or rate limit. Create keys with aliases
   `s7-engineer` and `s7-lead`, both in that team. Allow `s7-classifier` and no other
   model on each key. Give each key a `1` USD budget and a request limit of six. Keep
   the keys active until the harness asks you to block one.
5. Set up a separate Codex Responses gateway with two scoped keys for `gpt-5.2-codex`.
   Set each key's request limit to one. Use a different login from the brain model. The
   test checks the installed Codex version and gateway settings without sending a paid
   Codex request.
6. In `~/.config/campo/connections.yml`, add `s7-workload` and `s7-codex` under
   `connections`. Set each to its private gateway address or host port. Use the same
   address rules as in the
   [hosted tool settings](configuration.md#hosted-tools-for-sandbox-projects). If
   readiness omits the fail-closed setting, confirm it on the `s7-workload` entry.

## Run the check

Copy `tests/fixtures/hosted_tools/sandbox.yml` to a private directory outside the
checkout as `sandbox.yml`. Create a `private` folder next to it. Save the two LiteLLM
keys in `engineer.key` and `lead.key` in that folder. Save the two Codex keys in
`codex-engineer.key` and `codex-lead.key` in the same folder. Set each key file's mode
to `600`. Set `revision` in your copy of the YAML to the full commit ID under review. If
the host uses a package proxy, add its `packages` settings and turn off
`internet_access`. Keep the tool pins and grant selectors unchanged.

Run from the checkout root. Replace the paths and the example cost with yours. Choose an
evidence directory that doesn't exist yet.

```sh
python3 -m qualification.hosted_tools \
  --config /private/s7/sandbox.yml \
  --request-max-usd 0.01 \
  --evidence /private/s7/evidence \
  --allow-reset
```

The harness checks preflight, applies the fixture, and runs doctor. It requires the
standing lead and engineer checks to pass. It also checks that the observer has no tool
settings and that the HTTP route refuses its request. Next it launches six requests from
the engineer's own profile. One or two must succeed, and the rest must return budget
errors. A rate limit alone doesn't count.

1. When prompted, use LiteLLM's spend view to wait for the batch costs to post. Press
   Enter. The harness reads team spend and checks it against both the sum of response
   costs and the ceiling. If spend hasn't posted, the check fails. Don't retry on a team
   with prior spend.
2. At the next prompt, block `s7-engineer` in LiteLLM and press Enter as soon as the
   gateway confirms the block. The harness sends the next request with the installed
   engineer key without a restart or apply. It must get an access error, not a budget
   error. The lead's key must still work. When asked, unblock the engineer key and press
   Enter. Don't change any key files or sandbox settings.
3. The harness deletes and reapplies the sandbox, then runs doctor again. This step
   needs no operator action. After doctor passes, raise the same team's budget to three
   times the cost limit and press Enter. This gives the lead room to replay one request
   without changing the earlier budget result.

The lead replays the same input under its own grant. The harness compares the two run
records with `control_plane.run_record`. Both runs need at least three correct labels
out of four. Their fractions correct can differ by at most `0.25`.

## Keep evidence and clean up

Keep the evidence files and note the Campo commit, gateway version, route price, and
whether the upstream was a real model or a test service. The harness keeps the budget
result, sanitized labels, and two run records. It doesn't keep keys or model text. If a
check fails, keep the failure and any partial evidence. Don't report a pass.

Remove the VM with `./campo sandbox destroy hosted-tools-s7` and confirm the prompt.
Revoke the four test keys, remove the test team and gateways, delete the private key
files, and remove the two test connections from `connections.yml`. Keep the evidence you
need for review.
