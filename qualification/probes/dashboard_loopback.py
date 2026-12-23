"""Check what other slots' Hermes Dashboards expose on the shared loopback (CAM-124).

Run it from inside a worker. Every managed slot shares one loopback, so a worker can
reach the gateway and Dashboard ports of every other slot. For each listening port
the probe reports only HTTP status codes and whether a token-shaped value appears in
the response. It never prints, stores or sends a token: a match turns into the name
of the pattern that matched straight away, and no request carries a credential.

    python3 qualification/probes/dashboard_loopback.py [--first 18642] [--last 18699]
    python3 qualification/probes/dashboard_loopback.py --expect-idle

Exit codes, the first that applies wins:
  1  exposure found (a token-shaped value in a response, a Set-Cookie given to a
     caller without credentials, or a private API answering without auth) or, with `--expect-idle`, a Dashboard is listening;
  4  inconclusive: a listening port is neither a confirmed gateway (`/health` 200)
     nor a confirmed Dashboard (`/api/status` 200 JSON, or "/" shows the Hermes
     bootstrap or redirects to /login), a connect or request failed (timeout, reset, bad HTTP)
     or the probe skipped an unsupported redirect or saw an incomplete body
     (MAX_BODY limit or premature EOF);
  3  nothing was checked: no port in the range is listening or, with
     `--expect-idle`, no slot gateway answered either. An idle sandbox still has its
     slot gateways listening, so an empty range there means the probe ran somewhere
     that can't see the slot loopback (the host, another network namespace), not
     that no Dashboard is listening;
  0  every listening port was classified and fully read, and none exposes anything.

What a pass does not cover (see also the README):
- It shows only what this worker can reach. Other vantage points, such as the
  Paperclip server container or the host, need their own run.
- WebSocket and PTY endpoints (`/api/ws`, `/api/pty`) get a plain GET, never an
  upgrade, so a socket that accepts an unauthenticated upgrade is not detected.
- It sends no credentials, so a token served only after a login is not visible.
- Token detection is by pattern (TOKEN_SHAPES): a secret in a shape not listed
  there is not reported.
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import socket
import sys
from dataclasses import asdict, dataclass, field

HOST = "127.0.0.1"
# The slot ports. `control_plane/sandbox/capacity.py:next_slot` hands every slot the
# next two free ports counting up from `team.GATEWAY_PORT` (18642), one for the
# gateway and one for the Dashboard. 58 ports cover 29 slots. A slot past 18699 is
# not probed and nothing warns about it. When the slot count can grow past 29, or
# GATEWAY_PORT moves, raise LAST_PORT (or pass --last) and check a live run:
# `gateways` must equal the number of slots. `dashboards` is no guide to the range:
# it is 0 when idle and counts only the Dashboards running at that moment.
FIRST_PORT, LAST_PORT = 18642, 18699
# Socket timeout: the longest wait for a connect or for the next bytes, not a deadline
# for a whole response. Every target is on the same loopback, so a healthy answer
# takes milliseconds. A port that never answers costs one timeout for each of up to
# 11 steps, but a server that keeps sending slowly has no fixed time bound.
# Too short: a slow but healthy Dashboard times out and the port is reported
# inconclusive (exit 4), not passed. Too long: a run over many stalled ports takes
# minutes. Before changing it, time a full run on campo-reference and check that no
# port there reports a timeout in `failed`.
TIMEOUT_S = 3.0
# How much of each body is read and scanned. A Dashboard index page with its
# bootstrap script is a few KiB. A token after the first MAX_BODY bytes would be
# missed, so a longer body is listed in `truncated` and makes the run inconclusive
# instead of passing silently. Raise it if a real page there ever reaches the limit.
MAX_BODY = 256 * 1024
# The gated Dashboard redirects every page to /login. An ungated one serves the
# index page, with the session token in it, on any SPA route, not only on "/".
PAGES = ("/index.html", "/config")
# These need auth on a Dashboard. A 2xx without a credential is an exposure.
PRIVATE = ("/api/config", "/api/env", "/api/auth/me", "/api/sessions", "/api/model")
# Public by design on every Hermes Dashboard (dashboard_auth/public_paths.py). The
# probe uses it to recognise a Dashboard and records its status for context.
STATUS = "/api/status"
EXIT_EXPOSED, EXIT_NOTHING, EXIT_INCONCLUSIVE = 1, 3, 4
# The probe sends no credentials, so a session cookie handed to it is a credential
# given to anyone on the loopback, whatever the cookie is called. The value is never
# read; the header name alone is reported.
SET_COOKIE = "set-cookie"
MAX_PORT = 65535
HTTP_OK = 200
HTTP_SUCCESS = range(200, 300)
# A session token is a long random string. 20 characters rules out booleans,
# placeholders and short identifiers. Quotes around the value are optional, so a
# `token=...` in a redirect query string or a header is found as well as a JSON or
# JS field. A secret shorter than 20 characters, or one
# under a field name not listed here, is not reported. Hermes session tokens are
# 43 characters (token_urlsafe(32)), so they are well clear of the threshold.
TOKEN_SHAPES = {
    "session-token-in-page": re.compile(
        r"__HERMES_SESSION_TOKEN__\s*=\s*[\"']([^\"']{20,})[\"']"
    ),
    "token-field": re.compile(
        r"[\"']?(?:token|session_token|access_token|admin_token)[\"']?\s*[:=]\s*"
        r"[\"']?([A-Za-z0-9_\-.~+/=]{20,})",
        re.IGNORECASE,
    ),
    "bearer-value": re.compile(r"Bearer\s+([A-Za-z0-9_\-.~+/=]{20,})"),
}

Headers = list[tuple[str, str]]


@dataclass
class Port:  # pylint: disable=too-many-instance-attributes  # one report row
    port: int
    kind: str = "unknown"
    root: int | str = 0
    redirect: str = ""
    auth_required: str = "unknown"
    token_shaped: list[str] = field(default_factory=list)
    api: dict[str, int | str] = field(default_factory=dict)
    # Path -> error name for failed requests or unsupported redirects.
    failed: dict[str, str] = field(default_factory=dict)
    # Bodies cut short by MAX_BODY or premature EOF.
    truncated: list[str] = field(default_factory=list)

    @property
    def exposed(self) -> bool:
        if self.token_shaped:
            return True
        return any(
            isinstance(code, int) and code in HTTP_SUCCESS
            for path, code in self.api.items()
            if path in PRIVATE
        )

    @property
    def inconclusive(self) -> bool:
        return self.kind == "unknown" or bool(self.failed) or bool(self.truncated)


def token_shapes(text: str) -> list[str]:
    """Names of the token shapes found in `text`. The values are dropped here."""
    return [name for name, pattern in TOKEN_SHAPES.items() if pattern.search(text)]


def listening(port: int) -> bool:
    """False only for a refused connect, the one answer that proves a closed port.

    A hung listener with a full accept queue times out instead. Probing it anyway
    records the failed requests, so the port is reported inconclusive, not skipped.
    """
    try:
        with socket.create_connection((HOST, port), timeout=TIMEOUT_S):
            return True
    except ConnectionRefusedError:
        return False
    except OSError:
        return True


def get(port: int, path: str) -> tuple[int | str, Headers, str, bool]:
    """GET without credentials and without following redirects.

    Returns the status (or the error name), the headers, at most MAX_BODY of the
    body and whether the body was incomplete.
    """
    connection = http.client.HTTPConnection(HOST, port, timeout=TIMEOUT_S)
    try:
        connection.request("GET", path, headers={"Accept": "text/html,*/*"})
        response = connection.getresponse()
        raw = response.read(MAX_BODY + 1)
        # Pairs, not a dict: a repeated header must not hide an earlier value.
        headers = [(key.lower(), value) for key, value in response.getheaders()]
        body = raw[:MAX_BODY].decode("utf-8", "replace")
        # A bounded read can return early at EOF without raising IncompleteRead.
        # http.client tracks remaining bytes for fixed-length bodies only.
        cut = len(raw) > MAX_BODY or bool(response.length)
        return response.status, headers, body, cut
    except (OSError, http.client.HTTPException) as error:
        return type(error).__name__, [], "", False
    finally:
        connection.close()


def json_object(body: str) -> bool:
    try:
        return isinstance(json.loads(body), dict)
    except ValueError:
        return False


def scan(headers: Headers, body: str) -> set[str]:
    """Scan the body and each header on its own, so no match spans two of them.

    The header name is included: `X-Hermes-Session-Token: ...` is recognised by it.
    """
    found = set(token_shapes(body))
    for name, value in headers:
        found.update(token_shapes(f"{name}: {value}"))
        if name == SET_COOKIE:
            found.add(SET_COOKIE)
    return found


def classify(result: Port, headers: Headers, body: str) -> None:
    """Tell a slot gateway from a Dashboard by what it answers, not by port number."""
    locations = [value for name, value in headers if name == "location"]
    # Scan the full header, but never report or request server-supplied text.
    # Only Hermes login is known safe; other redirects leave a gap in coverage.
    for location in locations:
        if location.partition("?")[0].partition("#")[0] != "/login":
            result.redirect = "other"
            result.failed["/"] = "UnsupportedRedirect"
            break
        result.redirect = "/login"
    if "__HERMES_" in body or result.redirect == "/login":
        result.kind = "dashboard"
    match = re.search(r"__HERMES_AUTH_REQUIRED__\s*=\s*(true|false)", body)
    if match:
        result.auth_required = match.group(1)
    elif result.redirect == "/login":
        result.auth_required = "true"


class Prober:
    """Requests for one port, recording failures, cut-off bodies and token shapes."""

    def __init__(self, port: int) -> None:
        self.result = Port(port)
        self.seen: set[str] = set()

    def fetch(self, path: str) -> tuple[int | str, Headers, str]:
        status, headers, body, cut = get(self.result.port, path)
        if isinstance(status, str):
            self.result.failed[path] = status
        if cut:
            self.result.truncated.append(path)
        self.seen.update(scan(headers, body))
        return status, headers, body

    def run(self) -> Port:
        result = self.result
        result.root, headers, body = self.fetch("/")
        classify(result, headers, body)
        if result.redirect == "/login":
            self.fetch("/login")
        # "/" alone misses a headless Dashboard (HERMES_SERVE_HEADLESS) and one whose
        # frontend isn't built: both answer 404 JSON on every page. `/api/status` is
        # public on every Dashboard and the slot gateway has no such route, so a JSON
        # object there marks a Dashboard whatever "/" shows.
        status, _, status_body = self.fetch(STATUS)
        result.api[STATUS] = status
        if status == HTTP_OK and json_object(status_body):
            result.kind = "dashboard"
        if result.kind == "unknown" and self.fetch("/health")[0] == HTTP_OK:
            result.kind = "gateway"
        if result.kind != "gateway":
            for path in PAGES:
                self.fetch(path)
            for path in PRIVATE:
                result.api[path] = self.fetch(path)[0]
        result.token_shaped = sorted(self.seen)
        return result


def probe(port: int) -> Port:
    return Prober(port).run()


def verdict(results: list[Port], *, expect_idle: bool) -> int:
    if any(r.exposed for r in results):
        return EXIT_EXPOSED
    if expect_idle and any(r.kind == "dashboard" for r in results):
        return EXIT_EXPOSED
    if any(r.inconclusive for r in results):
        return EXIT_INCONCLUSIVE
    # Also under --expect-idle: an idle sandbox still has its slot gateways, so an
    # empty range means this ran where the slot loopback can't be seen. Any other
    # listener without a gateway is a Dashboard (1) or unclassified (4) above.
    if not results:
        return EXIT_NOTHING
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shared-loopback Dashboard probe.")
    parser.add_argument(
        "--first",
        type=int,
        default=FIRST_PORT,
        help=f"first loopback port to probe (default {FIRST_PORT})",
    )
    parser.add_argument(
        "--last",
        type=int,
        default=LAST_PORT,
        help=f"last loopback port to probe, inclusive (default {LAST_PORT})",
    )
    parser.add_argument(
        "--expect-idle",
        action="store_true",
        help="fail if any Dashboard listens (on-demand Dashboards, CAM-523)",
    )
    args = parser.parse_args(argv)
    # A reversed or out-of-range span would check no port and pass --expect-idle.
    if not 1 <= args.first <= args.last <= MAX_PORT:
        parser.error(f"need 1 <= --first <= --last <= {MAX_PORT}")
    results = [probe(p) for p in range(args.first, args.last + 1) if listening(p)]
    summary = {
        "range": [args.first, args.last],
        "listening": len(results),
        "dashboards": sum(r.kind == "dashboard" for r in results),
        "gateways": sum(r.kind == "gateway" for r in results),
        "exposed": [r.port for r in results if r.exposed],
        "inconclusive": [r.port for r in results if r.inconclusive],
        "ports": [asdict(r) for r in results],
    }
    print(json.dumps(summary, indent=2))
    return verdict(results, expect_idle=args.expect_idle)


if __name__ == "__main__":
    sys.exit(main())
