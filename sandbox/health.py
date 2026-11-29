"""Check the host endpoints before announcing that a sandbox is ready."""

import http.client
import json
import socket
import ssl
import subprocess

from sandbox.services import CHAT, ApiError, container, docker, wait

MODEL_HOST = "192.168.5.2"
ENDPOINTS = {
    "paperclip": ("/api/health", "status", "ok"),
    "zulip": ("/api/v1/server_settings", "zulip_version", None),
    "forgejo": ("/api/v1/version", "version", None),
}


def read_endpoint(
    host: str, port: int, path: str, context: ssl.SSLContext | None
) -> dict[str, object]:
    connection = http.client.HTTPConnection(host, port, timeout=5)
    if context is not None:
        # Route locally while checking the real Zulip hostname and guest certificate.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as plain:
            connection.sock = context.wrap_socket(plain, server_hostname=host)
    try:
        connection.request("GET", path)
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


def wait_endpoint(service: str, port: int, context: ssl.SSLContext | None) -> None:
    path, key, expected = ENDPOINTS[service]
    host = CHAT if context else "127.0.0.1"
    wait(
        f"{service} on host port {port}",
        lambda: read_endpoint(host, port, path, context),
        lambda result: result.get(key) == expected
        if expected
        else bool(result.get(key)),
        timeout=90,
    )


def check_forwarded(bindings: dict[str, int], certificate: str) -> None:
    context = ssl.create_default_context(cadata=certificate)
    for service in ENDPOINTS:
        wait_endpoint(
            service, bindings[service], context if service == "zulip" else None
        )


def check_host_model(name: str, port: int) -> None:
    try:
        models = read_endpoint("127.0.0.1", port, "/v1/models", None).get("data")
    except (RuntimeError, OSError, http.client.HTTPException) as error:
        raise RuntimeError(
            f"Start your OpenAI-compatible model server on 127.0.0.1:{port}."
        ) from error
    require_model(models, name, f"127.0.0.1:{port}")


def check_hermes_model(profile: str, name: str, port: int) -> None:
    address = f"{MODEL_HOST}:{port}"
    try:
        response = docker(
            "exec",
            "--user",
            "1000:1000",
            container("hermes", profile),
            "/opt/hermes/.venv/bin/python",
            "-c",
            "import http.client, sys\n"
            "connection = http.client.HTTPConnection(sys.argv[1], int(sys.argv[2]), timeout=5)\n"
            "connection.request('GET', '/v1/models')\n"
            "with connection.getresponse() as response:\n"
            "    if response.status != 200:\n"
            "        sys.exit(1)\n"
            "    sys.stdout.buffer.write(response.read(128 * 1024))",
            MODEL_HOST,
            str(port),
        )
        models = json.loads(response)["data"]
    except (
        RuntimeError,
        OSError,
        KeyError,
        ValueError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as error:
        raise RuntimeError(
            f"Hermes cannot read /v1/models at {address} inside the sandbox. "
            f"Check that the model server is running on host loopback port {port} "
            "and that Lima can reach it."
        ) from error
    require_model(models, name, address)


def require_model(models: object, name: str, address: str) -> None:
    if not isinstance(models, list) or not any(
        isinstance(model, dict) and model.get("id") == name for model in models
    ):
        raise RuntimeError(
            f"{address}/v1/models does not list {name}. Check the model name and port."
        )
