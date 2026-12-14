"""Run Docker commands and reach private HTTP listeners in the fixture."""

import json
import shutil
import subprocess


def docker(*args, input_data=None):
    executable = shutil.which("docker")
    if executable is None:
        raise RuntimeError("Docker is required for the disposable fixture")
    result = subprocess.run(  # noqa: S603 -- call Docker with fixture arguments and no shell
        [executable, *args],
        input=input_data,
        text=True,
        capture_output=True,
        timeout=180,
    )
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


class Http:
    def __init__(
        self, container: str, port: int, headers: dict[str, str] | None = None
    ) -> None:
        self.container = container
        self.base = f"http://127.0.0.1:{port}"
        self.headers = headers or {}
        self.cookies: dict[str, str] = {}

    def call(self, path, body=None, method=None, headers=None):
        request = {
            "url": self.base + path,
            "body": None if body is None else json.dumps(body),
            "method": method or ("GET" if body is None else "POST"),
            "headers": {
                "Content-Type": "application/json",
                "Cookie": "; ".join(self.cookies.values()),
                **self.headers,
                **(headers or {}),
            },
        }
        output = docker(
            "exec",
            "-i",
            self.container,
            "node",
            "-e",
            """
            const {url, ...options} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
            fetch(url, {...options, redirect: 'manual', signal: AbortSignal.timeout(8000)})
              .then(async res => {
                const body = await res.text();
                let parsed = null;
                try { parsed = JSON.parse(body); } catch {}
                console.log(JSON.stringify([res.status, parsed, res.headers.getSetCookie()]));
              }).catch(() => console.log('null'));
        """,
            input_data=json.dumps(request),
        )
        result = json.loads(output)
        if result is None:
            raise ConnectionError(f"Fixture listener is unavailable on {self.base}")
        status, payload, cookies = result
        for cookie in cookies:
            pair = cookie.split(";", 1)[0]
            self.cookies[pair.split("=", 1)[0]] = pair
        return status, payload

    def expect(self, path, body=None, method=None, status=200):
        code, payload = self.call(path, body, method)
        if code != status:
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, str) and len(error) < 200:
                raise AssertionError(
                    f"{method or ('POST' if body is not None else 'GET')} {path}: {code}: {error}"
                )
            raise AssertionError(
                f"{method or ('POST' if body is not None else 'GET')} {path}: expected {status}, got {code}"
            )
        return payload
