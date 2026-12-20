"""Check what other slots' Hermes Dashboards expose on the shared loopback (CAM-124).

Run it from inside a worker. Every managed slot shares one loopback, so a worker can
reach the gateway and Dashboard ports of every other slot. For each listening port
the probe reports only HTTP status codes and whether a token-shaped value appears in
the response. It never prints, stores or sends a token: a match turns into the name
of the pattern that matched straight away, and no request carries a credential.

    python3 qualification/probes/dashboard_loopback.py [--first 18642] [--last 18699]
    python3 qualification/probes/dashboard_loopback.py --expect-idle

Exit codes: 0 no exposure found; 1 exposure found (a token-shaped value in a
response, or a private API answering without auth) or, with `--expect-idle`, a
Dashboard is listening; 3 no port in the range is listening, so nothing was checked.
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
# Campo hands out gateway and Dashboard ports in pairs from 18642 upwards (one pair
# per slot). 58 ports cover 29 slots, about twice the 14 on campo-reference today.
FIRST_PORT, LAST_PORT = 18642, 18699
# Short, because every target is on the same loopback. A slow answer is reported as
# a timeout instead of holding up the remaining ports.
TIMEOUT_S = 3.0
# Enough of each body to include the bootstrap script of the Dashboard index page.
MAX_BODY = 256 * 1024
# The gated Dashboard redirects every page to /login. An ungated one serves the
# index page, with the session token in it, on any SPA route, not only on "/".
PAGES = ("/index.html", "/config")
# These need auth on a Dashboard. A 2xx without a credential is an exposure.
PRIVATE = ("/api/config", "/api/env", "/api/auth/me", "/api/sessions", "/api/model")
# Public by design in Hermes (dashboard_auth/public_paths.py), recorded for context.
PUBLIC = ("/api/status",)
EXIT_EXPOSED, EXIT_NOTHING = 1, 3
HTTP_OK = 200
HTTP_SUCCESS = range(200, 300)
# A session token is a long random string. 20 characters rules out booleans,
# placeholders and short identifiers while still catching any real token.
TOKEN_SHAPES = {
    "session-token-in-page": re.compile(
        r"__HERMES_SESSION_TOKEN__\s*=\s*[\"']([^\"']{20,})[\"']"
    ),
    "token-field": re.compile(
        r"[\"']?(?:token|session_token|access_token|admin_token)[\"']?\s*[:=]\s*"
        r"[\"']([A-Za-z0-9_\-.~+/=]{20,})[\"']",
        re.IGNORECASE,
    ),
    "bearer-value": re.compile(r"Bearer\s+([A-Za-z0-9_\-.~+/=]{20,})"),
}


@dataclass
class Port:
    port: int
    kind: str = "unknown"
    root: int | str = 0
    redirect: str = ""
    auth_required: str = "unknown"
    token_shaped: list[str] = field(default_factory=list)
    api: dict[str, int | str] = field(default_factory=dict)

    @property
    def exposed(self) -> bool:
        if self.token_shaped:
            return True
        return any(
            isinstance(code, int) and code in HTTP_SUCCESS
            for path, code in self.api.items()
            if path in PRIVATE
        )


def token_shapes(text: str) -> list[str]:
    """Names of the token shapes found in `text`. The values are dropped here."""
    return [name for name, pattern in TOKEN_SHAPES.items() if pattern.search(text)]


def listening(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=TIMEOUT_S):
            return True
    except OSError:
        return False


def get(port: int, path: str) -> tuple[int | str, dict[str, str], str]:
    """GET without credentials and without following redirects."""
    connection = http.client.HTTPConnection(HOST, port, timeout=TIMEOUT_S)
    try:
        connection.request("GET", path, headers={"Accept": "text/html,*/*"})
        response = connection.getresponse()
        body = response.read(MAX_BODY).decode("utf-8", "replace")
        headers = {key.lower(): value for key, value in response.getheaders()}
        return response.status, headers, body
    except (OSError, http.client.HTTPException) as error:
        return type(error).__name__, {}, ""
    finally:
        connection.close()


def scan(headers: dict[str, str], body: str) -> list[str]:
    return token_shapes(body + "\n" + "\n".join(headers.values()))


def classify(result: Port, headers: dict[str, str], body: str) -> None:
    """Tell a slot gateway from a Dashboard by what it answers, not by port number."""
    location = headers.get("location", "")
    if "__HERMES_" in body or "/login" in location:
        result.kind = "dashboard"
    match = re.search(r"__HERMES_AUTH_REQUIRED__\s*=\s*(true|false)", body)
    if match:
        result.auth_required = match.group(1)
    elif "/login" in location:
        result.auth_required = "true"
    # Only the path, so a query string can never carry anything sensitive out.
    result.redirect = location.split("?", 1)[0]


def probe(port: int) -> Port:
    result = Port(port)
    status, headers, body = get(port, "/")
    result.root = status
    classify(result, headers, body)
    seen = set(scan(headers, body))
    if result.redirect.startswith("/"):
        seen.update(scan(*get(port, result.redirect)[1:]))
    if result.kind == "unknown" and get(port, "/health")[0] == HTTP_OK:
        result.kind = "gateway"
    if result.kind != "gateway":
        for path in PAGES:
            seen.update(scan(*get(port, path)[1:]))
        for path in PUBLIC + PRIVATE:
            code, api_headers, api_body = get(port, path)
            result.api[path] = code
            seen.update(scan(api_headers, api_body))
    result.token_shaped = sorted(seen)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Shared-loopback Dashboard probe.")
    parser.add_argument("--first", type=int, default=FIRST_PORT)
    parser.add_argument("--last", type=int, default=LAST_PORT)
    parser.add_argument(
        "--expect-idle",
        action="store_true",
        help="fail if any Dashboard listens (on-demand Dashboards, CAM-523)",
    )
    args = parser.parse_args(argv)
    results = [probe(p) for p in range(args.first, args.last + 1) if listening(p)]
    dashboards = [r for r in results if r.kind == "dashboard"]
    exposed = [r.port for r in results if r.exposed]
    summary = {
        "range": [args.first, args.last],
        "listening": len(results),
        "dashboards": len(dashboards),
        "gateways": sum(r.kind == "gateway" for r in results),
        "exposed": exposed,
        "ports": [asdict(r) for r in results],
    }
    print(json.dumps(summary, indent=2))
    if exposed or (args.expect_idle and dashboards):
        return EXIT_EXPOSED
    if not results and not args.expect_idle:
        return EXIT_NOTHING
    return 0


if __name__ == "__main__":
    sys.exit(main())
