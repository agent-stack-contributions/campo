"""Warn when a local server cannot provide the configured context per slot."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

import pytest

from control_plane.sandbox import preflight
from control_plane.sandbox.model_context import context_warning


@contextmanager
def model_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


class PropsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload: dict[str, Any]
        if self.path == "/v1/models":
            status, payload = 200, {"data": [{"id": "local"}]}
        elif self.path == "/props":
            status, payload = 200, {"n_ctx": 131072, "n_parallel": 2}
        else:
            status, payload = 404, {}
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class ModelsHandler(PropsHandler):
    def do_GET(self):
        payload: dict[str, Any]
        if self.path == "/v1/models":
            status, payload = 200, {"data": [{"id": "local", "context_length": 65536}]}
        elif self.path == "/props":
            status, payload = 404, {}
        else:
            status, payload = 404, {}
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class NoContextHandler(PropsHandler):
    def do_GET(self):
        if self.path == "/props":
            self.send_error(404)
            return
        super().do_GET()


def test_props_warns_about_the_effective_context_per_slot():
    warning = context_warning({"data": []}, {"n_ctx": 131072, "n_parallel": 2}, 131072)
    assert warning is not None
    assert "65,536 tokens per slot" in warning
    assert "context_window 131,072" in warning
    assert "--ctx-size" in warning


def test_explicit_slot_values_are_not_divided_again():
    warning = context_warning(
        {"data": []},
        {
            "n_ctx": 262144,
            "n_parallel": 2,
            "slots": [{"n_ctx": 131072}, {"n_ctx": 65536}],
        },
        131072,
    )
    assert warning is not None
    assert "65,536 tokens per slot" in warning


@pytest.mark.parametrize(
    ("listing", "props"),
    [
        ({"data": [{"id": "local"}]}, {}),
        ({"data": [{"id": "local", "context_length": 131072}]}, {}),
        ({"data": []}, {"n_ctx": 131072, "n_parallel": 1}),
        ({"data": []}, {"n_ctx": "unknown", "n_parallel": 2}),
    ],
)
def test_missing_or_sufficient_context_fields_pass(listing, props):
    assert context_warning(listing, props, 131072) is None


def test_preflight_warns_from_props_without_failing(capsys):
    with model_server(PropsHandler) as port:
        results = preflight.model_results(
            {"model": {"name": "local", "port": port, "context_window": 131072}}
        )
    assert results[0].ok
    warning = capsys.readouterr().err
    assert "local at 127.0.0.1" in warning
    assert "65,536 tokens per slot" in warning
    assert "context_window 131,072" in warning


def test_preflight_warns_from_v1_models_when_props_are_absent(capsys):
    with model_server(ModelsHandler) as port:
        results = preflight.model_results(
            {"model": {"name": "local", "port": port, "context_window": 131072}}
        )
    assert results[0].ok
    assert "65,536 tokens per slot" in capsys.readouterr().err


def test_preflight_passes_when_server_exposes_no_context_fields(capsys):
    with model_server(NoContextHandler) as port:
        results = preflight.model_results(
            {"model": {"name": "local", "port": port, "context_window": 131072}}
        )
    assert results[0].ok
    assert capsys.readouterr().err == ""
