"""Check the host endpoints before announcing that a sandbox is ready."""

import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from control_plane.common.model_routes import HOST as MODEL_HOST
from control_plane.sandbox import models as model_routes
from control_plane.sandbox.model_context import context_warning
from control_plane.sandbox.services import (
    CHAT,
    FORGEJO_HEALTH_PATH,
    Api,
    ApiError,
    container,
    docker,
    sign_in_paperclip,
    wait,
)

HOST_PORT_SECONDS = 90
ENDPOINTS = {
    "paperclip": ("/api/health", "status", "ok"),
    "zulip": ("/api/v1/server_settings", "zulip_version", None),
    "forgejo": (FORGEJO_HEALTH_PATH, "status", "pass"),
}


def endpoint_key(model: dict[str, object]) -> str | None:
    """Read the endpoint-scoped key when the model selection names a key file."""
    path = model.get("api_key_file")
    if not path:
        return None
    try:
        with Path(str(path)).open() as key_file:
            mode = os.fstat(key_file.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise RuntimeError(
                    "model.api_key_file must be a private regular file (chmod 600)."
                )
            key = key_file.read(8193).strip()
    except OSError as error:
        raise RuntimeError(
            f"Campo cannot read the model endpoint key file {path}. Launch with "
            "model.api_key_file pointing at a file that holds the endpoint "
            "key. The operator signs in to the model provider on the trusted "
            "host; Campo never reads other host credentials."
        ) from error
    if not key:
        raise RuntimeError(
            f"The model endpoint key file {path} is empty. Write the endpoint "
            "key to it before launching the sandbox."
        )
    if len(key) > 8192 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", key):
        raise RuntimeError("The model endpoint key must be a single bearer token.")
    return key


def auth_failure(address: str, status: int, api_key: str | None) -> RuntimeError:
    if api_key:
        detail = (
            f"rejected the key read from model.api_key_file with HTTP {status}. "
            "Supply the endpoint key file that this endpoint accepts."
        )
    else:
        detail = (
            f"answered HTTP {status}, so the endpoint requires authentication. "
            "Set api_key_file for the selected model, "
            "or have the operator sign in to the model provider on the trusted "
            "host that runs the gateway."
        )
    return RuntimeError(
        f"{address}/v1/models {detail} Campo stops here: no fallback to another "
        "provider, no request that could spend paid API credits."
    )


def model_check_failure(address: str) -> RuntimeError:
    return RuntimeError(
        f"Hermes cannot read /v1/models at {address} inside the sandbox. "
        "Check that the server is running and that Lima can reach it."
    )


def read_endpoint(
    host: str,
    port: int,
    path: str,
    context: ssl.SSLContext | None,
    api_key: str | None = None,
) -> dict[str, object]:
    connection = http.client.HTTPConnection(host, port, timeout=5)
    if context is not None:
        # Route locally while checking the real Zulip hostname and guest certificate.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as plain:
            connection.sock = context.wrap_socket(plain, server_hostname=host)
    try:
        connection.request(
            "GET",
            path,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        )
        with connection.getresponse() as response:
            if response.status != 200:
                raise ApiError(path, response.status)
            try:
                value = json.loads(response.read(128 * 1024))
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise RuntimeError(
                    f"Unexpected response on local port {port}."
                ) from error
            if not isinstance(value, dict):
                raise RuntimeError(f"Unexpected response on local port {port}.")
            return value
    finally:
        connection.close()


def wait_endpoint(
    service: str,
    port: int,
    context: ssl.SSLContext | None,
    zulip_host: str = CHAT,
    *,
    timeout: int = HOST_PORT_SECONDS,
) -> None:
    path, key, expected = ENDPOINTS[service]
    host = zulip_host if context else "127.0.0.1"
    wait(
        f"{service} on host port {port}",
        lambda: read_endpoint(host, port, path, context),
        lambda result: (
            result.get(key) == expected if expected else bool(result.get(key))
        ),
        timeout=timeout,
    )


def check_forwarded(
    bindings: dict[str, int],
    certificate: str,
    zulip_host: str | None = None,
    *,
    paperclip_timeout: int = HOST_PORT_SECONDS,
) -> None:
    context = ssl.create_default_context(cadata=certificate)
    for service in ENDPOINTS:
        if service == "paperclip":
            wait_endpoint(service, bindings[service], None, timeout=paperclip_timeout)
        elif service == "zulip" and zulip_host:
            wait_endpoint(service, bindings[service], context, zulip_host)
        else:
            wait_endpoint(
                service, bindings[service], context if service == "zulip" else None
            )


def read_props(
    host: str, port: int, protocol: str, api_key: str | None
) -> dict[str, Any]:
    """Read optional server properties without making them a route requirement."""
    try:
        if protocol == "https":
            return check_tls_models(host, port, api_key, "/props")
        return read_endpoint(host, port, "/props", None, api_key)
    except (ApiError, RuntimeError, OSError, ValueError, http.client.HTTPException):
        return {}


def _is_local_host(host: str) -> bool:
    """True only for localhost or loopback IP addresses."""
    normalized = host.strip().rstrip(".").casefold()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def route_context_warning(
    model: dict[str, Any], listing: dict[str, Any], api_key: str | None
) -> str | None:
    """Build a warning from an already successful route probe."""
    context_window = model.get("context_window")
    if type(context_window) is not int or context_window <= 0:
        return None
    protocol, host, port = model_routes.address(model, guest=False)
    local = _is_local_host(host)
    # Never send bearer credentials to `/props` on remote third-party hosts.
    props = read_props(host, port, protocol, api_key) if local else {}
    warning = context_warning(
        listing,
        props,
        context_window,
        model_name=str(model["name"]),
        local_server=local,
    )
    if warning is None:
        return None
    return f"{model['name']} at {host}:{port}: {warning}"


def check_host_model(
    name: str, port: int, api_key: str | None = None, endpoint: str | None = None
) -> dict[str, Any]:
    protocol, host, port = (
        model_routes.origin(endpoint) if endpoint else ("http", "127.0.0.1", port)
    )
    address = f"{host}:{port}"
    try:
        # Only pass the key when present so unauthenticated checks stay simple.
        listing = (
            check_tls_models(host, port, api_key)
            if protocol == "https"
            else read_endpoint(host, port, "/v1/models", None, api_key)
            if api_key
            else read_endpoint(host, port, "/v1/models", None)
        )
        models = listing.get("data")
    except ApiError as error:
        if error.status in (401, 403):
            raise auth_failure(address, error.status, api_key) from error
        raise RuntimeError(
            f"Start your OpenAI-compatible model server on {address}."
        ) from error
    except (RuntimeError, OSError, http.client.HTTPException) as error:
        raise RuntimeError(
            f"Start your OpenAI-compatible model server on {address}."
        ) from error
    require_model(models, name, address)
    return listing


def check_tls_models(
    host: str, port: int, api_key: str | None, path: str = "/v1/models"
) -> dict[str, Any]:
    with_socket = http.client.HTTPSConnection(host, port, timeout=5)
    try:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        with_socket.request("GET", path, headers=headers)
        with with_socket.getresponse() as response:
            if response.status != 200:
                raise ApiError(path, response.status)
            value = json.loads(response.read(128 * 1024))
            if not isinstance(value, dict):
                raise ValueError("Invalid model listing.")
            return value
    finally:
        with_socket.close()


CLAUDE_API = "api.anthropic.com"
# One CONNECT through the operator's egress proxy. It proves the route without sending
# the OAuth token, so a check never draws on the subscription.
CONNECT_PROBE = (
    "import socket, sys\n"
    "host, port, target = sys.argv[1], int(sys.argv[2]), sys.argv[3]\n"
    "with socket.create_connection((host, port), timeout=5) as connection:\n"
    "    connection.sendall(('CONNECT ' + target + ':443 HTTP/1.1\\r\\n'"
    " 'Host: ' + target + ':443\\r\\n\\r\\n').encode())\n"
    "    line = connection.recv(256).split(b'\\r\\n')[0].decode('latin-1')\n"
    "print(line)\n"
)


def connect_status(line: str) -> int | None:
    parts = line.split()
    if len(parts) >= 2 and parts[0].startswith("HTTP/1.") and parts[1].isdigit():
        return int(parts[1])
    return None


def proxy_failure(address: str, line: str | None) -> RuntimeError:
    answer = f" It answered {line!r}." if line else ""
    return RuntimeError(
        f"The Claude egress proxy at {address} did not open a tunnel to "
        f"{CLAUDE_API}:443.{answer} Start the operator's CONNECT proxy and allow "
        f"{CLAUDE_API} on it. Campo stops here: no fallback to another provider."
    )


def check_host_proxy(port: int, endpoint: str | None = None) -> None:
    """Check the host's Claude egress proxy, as the sandbox would reach it."""
    _, host, port = (
        model_routes.origin(endpoint) if endpoint else ("http", "127.0.0.1", port)
    )
    address = f"{host}:{port}"
    request = f"CONNECT {CLAUDE_API}:443 HTTP/1.1\r\nHost: {CLAUDE_API}:443\r\n\r\n"
    try:
        with socket.create_connection((host, port), timeout=5) as connection:
            connection.sendall(request.encode())
            result = connection.recv(256).split(b"\r\n")[0].decode("latin-1")
    except OSError as error:
        raise proxy_failure(address, None) from error
    if connect_status(result) != 200:
        raise proxy_failure(address, result)


def check_hermes_proxy(profile: str, model: dict[str, Any]) -> None:
    """Check from the Hermes container that its CONNECT proxy reaches Anthropic."""
    _, host, port = model_routes.address(model, guest=True)
    address = f"{host}:{port}"
    try:
        result = docker(
            "exec",
            "--user",
            "1000:1000",
            container("hermes", profile),
            "/opt/hermes/.venv/bin/python",
            "-c",
            CONNECT_PROBE,
            host,
            str(port),
            CLAUDE_API,
        ).strip()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        raise proxy_failure(address, None) from error
    if connect_status(result) != 200:
        raise proxy_failure(address, result)


def fallback_primary(
    check: Callable[[], None], route: dict[str, Any], backup: dict[str, Any]
) -> None:
    """A primary with a fallback route may be down, such as a local server whose GPU
    runs something else. Hermes then uses the fallback, which must answer."""
    try:
        check()
    except RuntimeError as error:
        print(
            f"Warning: {route['name']} is not answering ({error}). Agents use "
            f"{backup['name']} until it does.",
            file=sys.stderr,
            flush=True,
        )


def check_hermes_route(profile: str, model: dict[str, Any], key: str | None) -> None:
    backup = model.get("fallback")
    if isinstance(backup, dict):
        # The key is the fallback route's; the primary endpoint never receives it.
        primary = {name: value for name, value in model.items() if name != "fallback"}
        check_hermes_route(profile, backup, key)
        fallback_primary(
            partial(check_hermes_route, profile, primary, None), primary, backup
        )
        return
    if model.get("transport") == model_routes.CLAUDE:
        check_hermes_proxy(profile, model)
        return
    port = model_routes.address(model, guest=True)[2]
    endpoint = model.get("endpoint")
    if endpoint:
        check_hermes_model(profile, model["name"], port, key, endpoint)
    else:
        check_hermes_model(profile, model["name"], port, key)


def check_hermes_model(
    profile: str,
    name: str,
    port: int,
    api_key: str | None = None,
    endpoint: str | None = None,
) -> None:
    protocol, host, port = (
        model_routes.address({"endpoint": endpoint}, guest=True)
        if endpoint
        else ("http", MODEL_HOST, port)
    )
    address = f"{host}:{port}"
    probe = (
        "import http.client, sys\n"
        "key = sys.stdin.readline().strip() if 'endpoint-key' in sys.argv[3:] else ''\n"
        "headers = {'Authorization': 'Bearer ' + key} if key else {}\n"
        "connect = http.client.HTTPSConnection if 'https' in sys.argv[3:] else http.client.HTTPConnection\n"
        "connection = connect(sys.argv[1], int(sys.argv[2]), timeout=5)\n"
        "connection.request('GET', '/v1/models', headers=headers)\n"
        "with connection.getresponse() as response:\n"
        "    if response.status in (401, 403):\n"
        "        sys.stdout.write('CAMPO_AUTH_' + str(response.status))\n"
        "    elif response.status == 200:\n"
        "        sys.stdout.buffer.write(response.read(128 * 1024))\n"
        "    else:\n"
        "        sys.exit(1)"
    )
    argv = ["exec"]
    if api_key:
        # Feed the endpoint key over stdin so it never appears in the guest's argv.
        argv.append("-i")
    argv += [
        "--user",
        "1000:1000",
        container("hermes", profile),
        "/opt/hermes/.venv/bin/python",
        "-c",
        probe,
        host,
        str(port),
    ]
    if protocol == "https":
        argv.append("https")
    if api_key:
        argv.append("endpoint-key")
    try:
        response = docker(*argv, data=f"{api_key}\n") if api_key else docker(*argv)
    except (
        RuntimeError,
        OSError,
        subprocess.TimeoutExpired,
    ) as error:
        raise model_check_failure(address) from error
    if response.startswith("CAMPO_AUTH_"):
        raise auth_failure(address, int(response[len("CAMPO_AUTH_") :]), api_key)
    try:
        models = json.loads(response)["data"]
    except (KeyError, TypeError, ValueError) as error:
        raise model_check_failure(address) from error
    require_model(models, name, address)


def require_model(models: object, name: str, address: str) -> None:
    if not isinstance(models, list) or not any(
        isinstance(model, dict) and model.get("id") == name for model in models
    ):
        raise RuntimeError(
            f"{address}/v1/models does not list {name}. Check the model name and port."
        )


def require_idle(port: int, email: str, password_file: Path) -> None:
    """Refuse upgrade while any Paperclip company has active runs."""
    from control_plane.sandbox import managed_models

    api = Api(f"http://127.0.0.1:{port}")
    sign_in_paperclip(api, email, password_file.read_text().strip())
    for company in api.call("/api/companies"):
        if managed_models.active_runs(api, company["id"]):
            raise RuntimeError(
                "Wait for active Paperclip runs to finish before upgrading."
            )


def probe_route_model(
    model: dict[str, Any],
    port: int,
    key: str | None,
    *,
    host_model_fn: Callable[..., dict[str, Any] | None] = check_host_model,
    proxy_fn: Callable[..., Any] = check_host_proxy,
) -> dict[str, Any] | None:
    """Probe one configured model route, returning its `/v1/models` listing."""
    endpoint = model.get("endpoint")
    if model.get("transport") == model_routes.CLAUDE:
        if not key:
            raise RuntimeError(
                "A claude_subscription model needs api_key_file with the "
                "token from `claude setup-token`."
            )
        proxy_fn(port, endpoint)
        return None
    if endpoint:
        return host_model_fn(model["name"], port, key, endpoint)
    return host_model_fn(model["name"], port, key)
