"""Tests for Campo's configurable local GPU power and hardware-wear cost meter."""

from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from control_plane.local_meter.nvml import EnergyReading
from control_plane.local_meter.pricing import MeterConfig, calculate_request_cost
from control_plane.local_meter.proxy import LocalMeterServer

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT / "components/model-gateway/local-meter/config.example.yaml"


def test_example_config_loads_and_computes_hardware_rate() -> None:
    config = MeterConfig.from_yaml(EXAMPLE_CONFIG)
    assert config.upstream_url == "http://127.0.0.1:18768"
    assert config.electricity_per_kwh == pytest.approx(0.34)
    assert config.currency_to_usd == pytest.approx(1.08)
    assert config.hardware_allocation_per_hour == pytest.approx(16000 / 26280)
    assert config.power.psu_efficiency == pytest.approx(0.90)
    assert config.power.gpu_indices == (0, 1)


def test_config_accepts_direct_hourly_hardware_allocation() -> None:
    config = MeterConfig.from_mapping(
        {
            "upstream_url": "http://127.0.0.1:18818",
            "electricity_per_kwh": 0.33658,
            "currency_to_usd": 1.08,
            "hardware_allocation_per_hour": 3.844584,
        }
    )
    assert config.hardware_allocation_per_hour == pytest.approx(3.844584)
    assert config.power.fallback_watts is None


@pytest.mark.parametrize(
    ("bad", "pattern"),
    [
        (
            {"upstream_url": "ftp://localhost:1234", "electricity_per_kwh": 0.3},
            "upstream_url",
        ),
        (
            {"upstream_url": "http://127.0.0.1:8000", "electricity_per_kwh": -0.1},
            "electricity_per_kwh",
        ),
        (
            {
                "upstream_url": "http://127.0.0.1:8000",
                "electricity_per_kwh": 0.3,
                "psu_efficiency": 1.2,
            },
            "psu_efficiency",
        ),
        (
            {
                "upstream_url": "http://127.0.0.1:8000",
                "electricity_per_kwh": 0.3,
                "hardware_cost": 5000,
            },
            "together",
        ),
        (
            {
                "upstream_url": "http://127.0.0.1:8000",
                "electricity_per_kwh": 0.3,
                "hardware_allocation_per_hour": 2.0,
                "hardware_cost": 5000,
                "hardware_lifetime_hours": 10000,
            },
            "not both",
        ),
        (
            {
                "upstream_url": "http://127.0.0.1:8000",
                "electricity_per_kwh": 0.3,
                "gpu_indices": [0, 0],
            },
            "duplicates",
        ),
    ],
)
def test_config_rejects_invalid_values(bad: dict[str, Any], pattern: str) -> None:
    with pytest.raises(ValueError, match=pattern):
        MeterConfig.from_mapping(bad)


def test_calculate_request_cost_from_nvml_energy_and_wear() -> None:
    config = MeterConfig.from_mapping(
        {
            "upstream_url": "http://127.0.0.1:18818",
            "electricity_per_kwh": 0.30,
            "currency_to_usd": 1.10,
            "hardware_allocation_per_hour": 3.60,
            "system_overhead_watts": 90.0,
            "psu_efficiency": 0.90,
        }
    )
    # 36 seconds = 0.01 hours; 36,000,000 mJ = 0.01 kWh GPU energy;
    # 90 W * 0.01 h = 0.0009 kWh overhead; total DC = 0.0109 kWh; wall = 0.0109 / 0.90
    result = calculate_request_cost(
        config,
        duration_seconds=36.0,
        start_energy_mj=100_000_000,
        end_energy_mj=136_000_000,
        concurrency_share=0.5,
    )
    assert result is not None
    expected_kwh = (0.0109 / 0.90) * 0.5
    expected_elec = expected_kwh * 0.30 * 1.10
    expected_wear = 0.01 * 3.60 * 1.10 * 0.5
    assert result.power_source == "nvml_energy_mj"
    assert result.energy_kwh == pytest.approx(expected_kwh)
    assert result.electricity_usd == pytest.approx(expected_elec)
    assert result.hardware_wear_usd == pytest.approx(expected_wear)
    assert result.total_usd == pytest.approx(expected_elec + expected_wear)


def test_counter_reset_omits_cost_unless_fallback_watts_configured() -> None:
    strict = MeterConfig.from_mapping(
        {"upstream_url": "http://127.0.0.1:18818", "electricity_per_kwh": 0.30}
    )
    assert (
        calculate_request_cost(
            strict,
            duration_seconds=10.0,
            start_energy_mj=500,
            end_energy_mj=100,
        )
        is None
    )
    with_fallback = MeterConfig.from_mapping(
        {
            "upstream_url": "http://127.0.0.1:18818",
            "electricity_per_kwh": 0.30,
            "fallback_watts": 360.0,
        }
    )
    est = calculate_request_cost(
        with_fallback,
        duration_seconds=10.0,
        start_energy_mj=500,
        end_energy_mj=100,
    )
    assert est is not None
    assert est.power_source == "configured_fallback_watts"
    assert est.energy_kwh == pytest.approx(0.001)
    assert est.electricity_usd == pytest.approx(0.0003)


class _FakeUpstream(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        body = json.dumps({"data": [{"id": "local-test"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(length).decode())
        if req.get("fail"):
            err = json.dumps({"error": {"message": "rate limited"}}).encode()
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        if req.get("stream"):
            chunks = [
                'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
                'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}\n\n',
                "data: [DONE]\n\n",
            ]
            payload = "".join(chunks).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        body = json.dumps(
            {
                "id": "chatcmpl-1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "total_tokens": 12,
                },
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_proxy_injects_cost_on_json_and_sse_and_passes_models() -> None:
    upstream = HTTPServer(("127.0.0.1", 0), _FakeUpstream)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()

    readings = iter(
        [
            EnergyReading(1_000_000, 1, "nvml_energy_mj"),
            EnergyReading(4_600_000, 1, "nvml_energy_mj"),
            EnergyReading(5_000_000, 1, "nvml_energy_mj"),
            EnergyReading(8_600_000, 1, "nvml_energy_mj"),
        ]
    )
    config = MeterConfig(
        upstream_url=f"http://127.0.0.1:{upstream.server_port}",
        electricity_per_kwh=0.40,
        listen=("127.0.0.1", 0),
        hardware_allocation_per_hour=3.60,
    )
    meter = LocalMeterServer(config, energy_reader=lambda: next(readings))
    meter_thread = threading.Thread(target=meter.serve_forever, daemon=True)
    meter_thread.start()

    try:
        # 1. GET /v1/models passes through untouched
        conn = http.client.HTTPConnection("127.0.0.1", meter.server_port, timeout=5)
        conn.request("GET", "/v1/models")
        models = json.loads(conn.getresponse().read().decode())
        conn.close()
        assert models == {"data": [{"id": "local-test"}]}

        # 2. Non-streaming POST injects usage.cost and cost_details
        conn = http.client.HTTPConnection("127.0.0.1", meter.server_port, timeout=5)
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({"model": "local-test", "stream": False}).encode(),
            headers={"Content-Type": "application/json"},
        )
        body = json.loads(conn.getresponse().read().decode())
        conn.close()
        assert body["usage"]["cost"] > 0
        assert body["usage"]["cost_details"]["power_source"] == "nvml_energy_mj"
        assert body["usage"]["cost_details"]["electricity_usd"] == pytest.approx(0.0004)

        # 3. Streaming SSE POST injects usage.cost on the final usage chunk
        conn = http.client.HTTPConnection("127.0.0.1", meter.server_port, timeout=5)
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({"model": "local-test", "stream": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        raw_sse = conn.getresponse().read().decode()
        conn.close()
        assert 'data: {"choices":[{"delta":{"content":"hi"}}]}' in raw_sse
        assert "data: [DONE]" in raw_sse
        usage_lines = [
            json.loads(line[5:].strip())
            for line in raw_sse.splitlines()
            if line.startswith("data:") and '"usage"' in line
        ]
        assert len(usage_lines) == 1
        assert usage_lines[0]["usage"]["cost"] > 0
        assert (
            usage_lines[0]["usage"]["cost_details"]["power_source"] == "nvml_energy_mj"
        )
    finally:
        meter.shutdown()
        meter.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_non_200_metered_response_releases_concurrency_slot() -> None:
    upstream = HTTPServer(("127.0.0.1", 0), _FakeUpstream)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()

    readings = iter(
        [
            EnergyReading(1_000_000, 1, "nvml_energy_mj"),
            EnergyReading(2_000_000, 1, "nvml_energy_mj"),
            EnergyReading(2_000_000, 1, "nvml_energy_mj"),
            EnergyReading(5_600_000, 1, "nvml_energy_mj"),
        ]
    )
    config = MeterConfig(
        upstream_url=f"http://127.0.0.1:{upstream.server_port}",
        electricity_per_kwh=0.40,
        listen=("127.0.0.1", 0),
        hardware_allocation_per_hour=3.60,
    )
    meter = LocalMeterServer(config, energy_reader=lambda: next(readings))
    meter_thread = threading.Thread(target=meter.serve_forever, daemon=True)
    meter_thread.start()

    try:
        # First request returns HTTP 429; it must still release its concurrency slot.
        conn = http.client.HTTPConnection("127.0.0.1", meter.server_port, timeout=5)
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({"model": "local-test", "fail": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 429

        # Subsequent 200 request must see concurrency_share == 1.0 (no slot leak).
        conn = http.client.HTTPConnection("127.0.0.1", meter.server_port, timeout=5)
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({"model": "local-test", "stream": False}).encode(),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        body = json.loads(resp.read().decode())
        conn.close()
        assert resp.status == 200
        assert body["usage"]["cost_details"]["concurrency_share"] == pytest.approx(1.0)
    finally:
        meter.shutdown()
        meter.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_overlapping_requests_sum_to_exact_measured_energy_and_cost() -> None:
    """When request A outlives request B, A + B must equal the exact total delta."""
    a_entered = threading.Event()
    b_finished = threading.Event()

    class _CoordinatedUpstream(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode())
            if req.get("tag") == "A":
                a_entered.set()
                assert b_finished.wait(timeout=5)
            body = json.dumps(
                {
                    "id": f"chatcmpl-{req.get('tag')}",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "total_tokens": 12,
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _CoordinatedUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    # Exact deterministic timeline:
    # t=0 (E=0): A starts; t=10 (E=100M): B starts; t=20 (E=200M): B ends; t=30 (E=300M): A ends.
    times = iter([0.0, 10.0, 20.0, 30.0])
    energies = iter(
        [
            EnergyReading(0, 1, "nvml_energy_mj"),
            EnergyReading(100_000_000, 1, "nvml_energy_mj"),
            EnergyReading(200_000_000, 1, "nvml_energy_mj"),
            EnergyReading(300_000_000, 1, "nvml_energy_mj"),
        ]
    )
    config = MeterConfig(
        upstream_url=f"http://127.0.0.1:{upstream.server_port}",
        electricity_per_kwh=0.36,
        listen=("127.0.0.1", 0),
        hardware_allocation_per_hour=3.60,
        currency_to_usd=1.0,
    )
    meter = LocalMeterServer(
        config,
        energy_reader=lambda: next(energies),
        clock=lambda: next(times),
    )
    threading.Thread(target=meter.serve_forever, daemon=True).start()

    results: dict[str, dict[str, Any]] = {}

    def call(tag: str) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", meter.server_port, timeout=5)
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({"model": "local-test", "tag": tag}).encode(),
            headers={"Content-Type": "application/json"},
        )
        results[tag] = json.loads(conn.getresponse().read().decode())
        conn.close()

    try:
        thread_a = threading.Thread(target=call, args=("A",))
        thread_a.start()
        assert a_entered.wait(timeout=5)
        call("B")
        b_finished.set()
        thread_a.join(timeout=5)
        assert not thread_a.is_alive()

        usage_a = results["A"]["usage"]
        usage_b = results["B"]["usage"]
        expected_total = calculate_request_cost(
            config,
            duration_seconds=30.0,
            start_energy_mj=0,
            end_energy_mj=300_000_000,
            concurrency_share=1.0,
        )
        assert expected_total is not None
        assert usage_a["cost_details"]["concurrency_share"] == pytest.approx(
            25.0 / 30.0
        )
        assert usage_b["cost_details"]["concurrency_share"] == pytest.approx(0.5)
        assert usage_a["cost_details"]["energy_kwh"] + usage_b["cost_details"][
            "energy_kwh"
        ] == pytest.approx(expected_total.energy_kwh)
        assert usage_a["cost"] + usage_b["cost"] == pytest.approx(
            expected_total.total_usd
        )
    finally:
        meter.shutdown()
        meter.server_close()
        upstream.shutdown()
        upstream.server_close()
