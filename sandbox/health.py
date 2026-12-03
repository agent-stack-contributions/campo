"""Check the host endpoints before announcing that a sandbox is ready."""

import http.client
import json
import os
import re
import socket
import ssl
import stat
import subprocess
from pathlib import Path
from typing import Any

from sandbox import models as model_routes
from sandbox.services import (
    CHAT,
    FORGEJO_HEALTH_PATH,
    ApiError,
    container,
    docker,
    wait,
)

MODEL_HOST = "192.168.5.2"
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
            "Set model.api_key_file in the sandbox YAML, "
            "or have the operator sign in to the model provider on the trusted "
            "host that runs the gateway."
        )
    return RuntimeError(
        f"{address}/v1/models {detail} Campo stops here: no fallback to another "
        "provider, no request that could spend paid API credits."
    )


def model_check_failure(address: str, port: int) -> RuntimeError:
    return RuntimeError(
        f"Hermes cannot read /v1/models at {address} inside the sandbox. Check "
        f"that the model server is running on host loopback port {port} and "
        "that Lima can reach it."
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
    service: str, port: int, context: ssl.SSLContext | None, zulip_host: str = CHAT
) -> None:
    path, key, expected = ENDPOINTS[service]
    host = zulip_host if context else "127.0.0.1"
    wait(
        f"{service} on host port {port}",
        lambda: read_endpoint(host, port, path, context),
        lambda result: result.get(key) == expected
        if expected
        else bool(result.get(key)),
        timeout=90,
    )


def check_forwarded(
    bindings: dict[str, int], certificate: str, zulip_host: str | None = None
) -> None:
    context = ssl.create_default_context(cadata=certificate)
    for service in ENDPOINTS:
        if service == "zulip" and zulip_host:
            wait_endpoint(service, bindings[service], context, zulip_host)
        else:
            wait_endpoint(
                service, bindings[service], context if service == "zulip" else None
            )


def check_host_model(
    name: str, port: int, api_key: str | None = None, endpoint: str | None = None
) -> None:
    protocol, host, port = (
        model_routes.origin(endpoint) if endpoint else ("http", "127.0.0.1", port)
    )
    address = f"{host}:{port}"
    try:
        # Only pass the key when present so unauthenticated checks stay simple.
        models = (
            check_tls_models(host, port, api_key)
            if protocol == "https"
            else read_endpoint(host, port, "/v1/models", None, api_key)
            if api_key
            else read_endpoint(host, port, "/v1/models", None)
        ).get("data")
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


def check_tls_models(host: str, port: int, api_key: str | None) -> dict[str, Any]:
    with_socket = http.client.HTTPSConnection(host, port, timeout=5)
    try:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        with_socket.request("GET", "/v1/models", headers=headers)
        with with_socket.getresponse() as response:
            if response.status != 200:
                raise ApiError("/v1/models", response.status)
            value = json.loads(response.read(128 * 1024))
            if not isinstance(value, dict):
                raise ValueError("Invalid model listing.")
            return value
    finally:
        with_socket.close()


def check_hermes_route(profile: str, model: dict[str, Any], key: str | None) -> None:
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
        raise model_check_failure(address, port) from error
    if response.startswith("CAMPO_AUTH_"):
        raise auth_failure(address, int(response[len("CAMPO_AUTH_") :]), api_key)
    try:
        models = json.loads(response)["data"]
    except (KeyError, TypeError, ValueError) as error:
        raise model_check_failure(address, port) from error
    require_model(models, name, address)


def require_model(models: object, name: str, address: str) -> None:
    if not isinstance(models, list) or not any(
        isinstance(model, dict) and model.get("id") == name for model in models
    ):
        raise RuntimeError(
            f"{address}/v1/models does not list {name}. Check the model name and port."
        )
