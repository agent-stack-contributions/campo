"""Native profile API fixtures; these never execute a model turn."""

import json
import subprocess
import time
import urllib.error
import urllib.request


def run_native(*args, check=True):
    p = subprocess.run(list(args), capture_output=True, text=True, timeout=900)  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
    if check:
        assert p.returncode == 0, p.stdout + p.stderr
    return p


def profile_api(profile_keys, i, path, body=None, key=None):
    request = urllib.request.Request(
        f"http://127.0.0.1:{18501 + i}" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": "Bearer " + (key or profile_keys[i]),
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 -- literal loopback HTTP origin; only the fixture port and API path vary
        return json.load(response)


def wait_for_gateway(api, i):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            return api(i, "/health/detailed")
        except (urllib.error.URLError, OSError, TimeoutError):
            time.sleep(1)
    raise AssertionError("Native named-profile gateway did not become ready")
