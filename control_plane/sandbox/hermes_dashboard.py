"""One RPC helper for the Hermes Dashboard of a managed profile's slot.

The Dashboard listens only inside Paperclip's network namespace and its token
stays in the Paperclip server container. Each invocation runs one static node
script there with `docker exec -i`. The request travels as JSON on stdin and
can carry secrets (PUT /api/env), so it never appears in argv. The script reads
the token itself, refuses redirects and any path outside /api/, and prints only
`METHOD path-without-query returned HTTP status` on failure, never a body.

Each Docker invocation has a time limit. Gateway start uses the sandbox start wait
so a worker can load its credentials before we check its state.
"""

import json
import re
from typing import Any
from urllib.parse import quote, urlsplit

from control_plane.sandbox import install_time
from control_plane.sandbox.services import container, docker

METHODS = ("GET", "PUT", "POST", "DELETE")
# Absolute-path references only. A scheme, host or protocol-relative path would
# send the session token to another origin.
PATH = re.compile(r"^/api/[^\s]*$")
# team.slot_entry names the token file dashboard-<uid>; the slot worker is slot-<uid>.
TOKEN_FILE = re.compile(r"^dashboard-(?P<uid>\d+)$")

SCRIPT = r"""
const fs = require("node:fs");
const {slot, profile, op, calls = [], startSeconds} = JSON.parse(fs.readFileSync(0, "utf8"));
const METHODS = ["GET", "PUT", "POST", "DELETE"];
const origin = new URL(slot.adminUrl).origin;
const auth = fs.readFileSync(slot.adminTokenFile, "utf8").trim();
async function request(path, method = "GET", data, allowMissing = false) {
    if (!METHODS.includes(method)) throw Error("Refused Dashboard method");
    if (typeof path !== "string" || !/^\/api\/[^\s]*$/.test(path) || path.startsWith("//")) {
        throw Error("Refused Dashboard path for " + method);
    }
    const url = new URL(path, origin);
    if (url.origin !== origin) throw Error("Refused Dashboard path for " + method);
    const response = await fetch(url, {
        method, redirect: "error", signal: AbortSignal.timeout(8000),
        headers: {"X-Hermes-Session-Token": auth, "Content-Type": "application/json"},
        body: data === undefined ? undefined : JSON.stringify(data),
    });
    if (allowMissing && response.status === 404) {
        await response.body?.cancel();
        return null;
    }
    if (!response.ok) {
        await response.body?.cancel();
        throw Error(method + " " + path.split("?")[0] + " returned HTTP " + response.status);
    }
    const text = await response.text();
    try { return text ? JSON.parse(text) : null; } catch { return null; }
}
const suffix = "?profile=" + encodeURIComponent(profile);
const status = () => request("/api/status" + suffix);
const sleep = () => new Promise(resolve => setTimeout(resolve, 600));
async function gatewayAction(verb, deadline) {
    const action = await request("/api/gateway/" + verb + suffix, "POST");
    for (let i = 0; deadline === undefined ? i < 25 : performance.now() < deadline; i++) {
        const result = await request("/api/actions/gateway-" + verb + "/status?lines=1");
        if (result.pid !== action.pid) throw Error(`Profile ${verb} action changed`);
        if (!result.running) {
            if (result.exit_code !== 0) throw Error(`Profile ${verb} action failed`);
            return;
        }
        await sleep();
    }
    throw Error(`Profile ${verb} action did not finish`);
}
async function gatewayStop() {
    const before = await status();
    if (!before.gateway_running) return;
    // The dashboard acknowledges the spawn before the native stop command exits.
    await gatewayAction("stop");
    for (let i = 0; i < 30 && (await status()).gateway_running; i++) await sleep();
    if ((await status()).gateway_running) throw Error("Profile did not stop");
}
async function gatewayStart() {
    // A native start also recovers a supervisor left down by an interrupted apply.
    const deadline = performance.now() + startSeconds * 1000;
    await gatewayAction("start", deadline);
    while (performance.now() < deadline) {
        const result = await request("/api/gateway/lifecycle" + suffix + "&desired=running", "PUT");
        if (result.settled && (await status()).gateway_state === "running") return;
        await sleep();
    }
    // Name the state the dashboard reports; it holds no credentials.
    const last = await status().catch(() => ({}));
    const state = Object.entries(last).filter(([name, value]) =>
        name.startsWith("gateway") && ["string", "boolean", "number"].includes(typeof value));
    const started = await request("/api/actions/gateway-start/status?lines=12").catch(() => ({lines: []}));
    throw Error("Profile did not return to running: " + JSON.stringify(Object.fromEntries(state)).slice(0, 600)
        + " start output: " + JSON.stringify((started.lines || []).map(line => String(line).slice(0, 200))));
}
(async () => {
    if (op === "gateway_stop") return gatewayStop();
    if (op === "gateway_start") return gatewayStart();
    if (op !== "calls") throw Error("Refused Dashboard operation");
    const results = [];
    for (const {method, path, body, allowMissing} of calls) {
        results.push(await request(path, method, body, allowMissing === true));
    }
    process.stdout.write(JSON.stringify(results));
})().catch(error => { console.error(error.message); process.exitCode = 1; });
"""


def slot_uid(slot: dict[str, Any]) -> str:
    """Read the worker UID from the slot's Dashboard token file name."""
    match = TOKEN_FILE.fullmatch(str(slot["adminTokenFile"]).rsplit("/", 1)[-1])
    if match is None or int(match["uid"]) == 0:
        raise RuntimeError("The slot's Dashboard token file has an unexpected name.")
    return match["uid"]


def slot_container(slot: dict[str, Any]) -> str:
    return container("paperclip", "slot-" + slot_uid(slot))


def query(profile: str) -> str:
    return "?profile=" + quote(profile, safe="")


def check(method: str, path: str) -> None:
    if method not in METHODS:
        raise ValueError(f"Refused Dashboard method {method!r}.")
    if not PATH.fullmatch(path) or path.startswith("//"):
        raise ValueError("Refused a Dashboard path outside /api/.")


def invoke(slot: dict[str, Any], profile: str, op: str, calls: list[Any]) -> str:
    operation = {}
    request: dict[str, Any] = {
        "slot": {
            "adminUrl": slot["adminUrl"],
            "adminTokenFile": slot["adminTokenFile"],
        },
        "profile": profile,
        "op": op,
        "calls": calls,
    }
    if op == "gateway_start":
        wait = install_time.current().dashboard
        request["startSeconds"] = wait
        operation["timeout"] = wait + install_time.OVERHEAD
    from control_plane.sandbox import dashboard_lease, install

    port = urlsplit(slot["adminUrl"]).port
    if port is None:
        raise ValueError("Missing Dashboard port")
    with dashboard_lease.client(install.PRIVATE, port):
        return docker(
            "exec",
            "-i",
            container("paperclip", "server"),
            "node",
            "-e",
            SCRIPT,
            data=json.dumps(request),
            reason=True,
            **operation,
        )


def call(slot: dict[str, Any], profile: str, calls: list[dict[str, Any]]) -> list[Any]:
    """Send Dashboard requests in order and return each parsed JSON response.

    A call is {method, path, body?, allowMissing?}. A 404 on an allowMissing
    call, or an empty response, gives None. The first failure stops the batch.
    """
    for item in calls:
        check(item["method"], item["path"])
    output = invoke(slot, profile, "calls", calls)
    try:
        results = json.loads(output)
    except ValueError:
        raise RuntimeError("The Hermes Dashboard returned unreadable output.") from None
    if not isinstance(results, list) or len(results) != len(calls):
        raise RuntimeError("The Hermes Dashboard returned unexpected output.")
    return results


def put_soul(slot: dict[str, Any], profile: str, content: str) -> None:
    path = f"/api/profiles/{quote(profile, safe='')}/soul"
    call(slot, profile, [{"method": "PUT", "path": path, "body": {"content": content}}])


def put_env(slot: dict[str, Any], profile: str, key: str, value: str) -> None:
    call(slot, profile, [env_call(profile, key, value)])


def put_config(slot: dict[str, Any], profile: str, config: dict[str, Any]) -> None:
    call(slot, profile, [config_call(profile, config)])


def env_call(profile: str, key: str, value: str | None) -> dict[str, Any]:
    """Set an env var, or delete it (tolerating a missing one) when value is None."""
    body = {"profile": profile, "key": key}
    if value is None:
        return {
            "method": "DELETE",
            "path": "/api/env",
            "body": body,
            "allowMissing": True,
        }
    return {"method": "PUT", "path": "/api/env", "body": body | {"value": value}}


def config_call(profile: str, config: dict[str, Any]) -> dict[str, Any]:
    return {
        "method": "PUT",
        "path": "/api/config" + query(profile),
        "body": {"config": config},
    }


def gateway_stop(slot: dict[str, Any], profile: str) -> None:
    """Stop a running gateway. This waits at most about 35 s."""
    invoke(slot, profile, "gateway_stop", [])


def gateway_start(slot: dict[str, Any], profile: str) -> None:
    """Start the gateway and wait until it settles in running."""
    invoke(slot, profile, "gateway_start", [])
