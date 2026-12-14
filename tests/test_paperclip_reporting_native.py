"""Send requests through the pinned reporting proxy on a disposable Docker network."""

import os
import re
from contextlib import ExitStack
from functools import partial
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer
from threading import Thread
from uuid import uuid4

import pytest
import yaml

from tests.native_hermes_hire.check import eventually
from tests.native_hermes_hire.transport import docker

ROOT = (
    Path(__file__).resolve().parents[1] / "components/orchestration/paperclip/reporting"
)
CURL_IMAGE = "curlimages/curl@sha256:9a1ed35addb45476afa911696297f8e115993df459278ed036182dd2cd22b67b"
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_NATIVE_PAPERCLIP_REPORTING") != "1",
    reason="requires the pinned HAProxy image on a disposable Docker network",
)


class PaperclipStub(BaseHTTPRequestHandler):
    """Return success for requests that reach the upstream socket."""

    def log_message(self, *_args):
        pass

    def do_POST(self):
        self.send_response(200)
        self.end_headers()

    do_PATCH = do_POST


def request(client, method, path):
    try:
        response = docker(
            "exec",
            client,
            "curl",
            "--silent",
            "--show-error",
            "--path-as-is",
            "--max-time",
            "4",
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}",
            "--request",
            method,
            "http://reporting:18610" + path,
        )
    except RuntimeError as error:
        if "Failed to connect" not in str(error):
            raise
        raise ConnectionError from error
    return int(response)


def test_native_reporting_acl(tmp_path):
    image = yaml.safe_load((ROOT / "compose.yml").read_text())["services"]["reporting"][
        "image"
    ]
    network = "reporting-check-" + uuid4().hex[:8]
    admitted, other, proxy = (
        network + "-" + name for name in ("admitted", "other", "proxy")
    )
    admitted_sources = tmp_path / "sources"
    with (
        ExitStack() as cleanup,
        UnixStreamServer(str(tmp_path / "api.sock"), PaperclipStub) as upstream,
    ):
        thread = Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        cleanup.callback(upstream.shutdown)
        docker("network", "create", "--internal", network)
        cleanup.callback(docker, "network", "rm", network)
        for client in (admitted, other):
            docker(
                "run",
                "-d",
                "--rm",
                "--pull",
                "never",
                "--network",
                network,
                "--name",
                client,
                "--entrypoint",
                "/bin/sleep",
                CURL_IMAGE,
                "120",
            )
            cleanup.callback(docker, "stop", "-t", "1", client)
        ip = docker(
            "inspect",
            "--format",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
            admitted,
        )
        assert re.fullmatch(r"[0-9.]+", ip)
        admitted_sources.write_text(ip + "\n")
        docker(
            "run",
            "-d",
            "--rm",
            "--pull",
            "never",
            "--network",
            network,
            "--name",
            proxy,
            "--network-alias",
            "reporting",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--env",
            "PAPERCLIP_UPSTREAM_HOST=paperclip.fixture",
            "--mount",
            f"type=bind,src={ROOT / 'haproxy.cfg'},dst=/usr/local/etc/haproxy/haproxy.cfg,readonly",
            "--mount",
            f"type=bind,src={tmp_path},dst=/run/paperclip,readonly",
            "--mount",
            f"type=bind,src={admitted_sources},dst=/etc/haproxy/reporting-sources,readonly",
            image,
        )
        cleanup.callback(docker, "stop", "-t", "1", proxy)
        checks = (
            (admitted, "POST", "/api/issues/ENG-42/comments", 200),
            (admitted, "PATCH", "/api/issues/ENG-42", 200),
            (
                admitted,
                "PATCH",
                "/api/issues/12345678-1234-1234-1234-123456789abc",
                200,
            ),
            (admitted, "PATCH", "/api/issues/ENG-42%2Fattachments", 403),
            (admitted, "POST", "/api/issues/ENG-42/attachments", 403),
            (admitted, "GET", "/api/issues/ENG-42", 200),
            (admitted, "GET", "/api/issues/ENG-42/comments", 403),
            (other, "POST", "/api/issues/ENG-42/comments", 403),
        )
        for client, method, path, expected in checks:
            try:
                actual = eventually(
                    "proxy response", partial(request, client, method, path), timeout=15
                )
            except AssertionError as error:
                raise AssertionError(docker("logs", proxy)) from error
            print(
                f"{'admitted' if client == admitted else 'unadmitted'} {method} {path}: {actual}"
            )
            assert actual == expected
