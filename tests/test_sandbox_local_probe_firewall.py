"""Check that the guest firewall allows delivery health probes only to local endpoints."""

import json
from pathlib import Path

import pytest

from control_plane.sandbox import delivery, doctor_checks, guest_network, install

REPO = Path(__file__).resolve().parents[1]
POLICY_DIR = REPO / "control_plane/sandbox"


def stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "source"
    (root / "control_plane/sandbox").mkdir(parents=True)
    for name in install.POLICY_FILES.values():
        (root / "control_plane/sandbox" / name).write_bytes(
            (POLICY_DIR / name).read_bytes()
        )
    monkeypatch.setattr(install, "ROOT", root)
    monkeypatch.setattr(install, "PRIVATE", tmp_path / "private")
    install.PRIVATE.mkdir()
    return root


def render(monkeypatch: pytest.MonkeyPatch, *, policy: str = install.OFFLINE) -> str:
    applied: list[str] = []

    def run(*args: str, capture: bool = False, data: str | None = None) -> str:
        if args[:3] == ("ip", "-4", "-json"):
            return '[{"dev": "ens3"}]'
        if args[:3] == ("ip", "-6", "-json"):
            return "[]"
        if args == ("sudo", "nft", "-f", "-"):
            applied.append(data or "")
        return ""

    monkeypatch.setattr(install, "run", run)
    install.guarded_network(policy=policy, install_tools=False)
    assert len(applied) == 1
    return applied[0]


def write_routing(private: Path, payload: object) -> None:
    target = private / "delivery" / "routing.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload))


def split_chains(rules: str) -> tuple[str, str]:
    _, rest = rules.split("chain output {", maxsplit=1)
    output, forward = rest.split("chain forward {", maxsplit=1)
    return output, forward


@pytest.mark.parametrize(
    "policy", [install.OFFLINE, install.INTERNET, guest_network.SPLIT]
)
def test_output_allows_only_keyless_local_model_probes(guest, monkeypatch, policy):
    stage(monkeypatch, guest)
    (install.PRIVATE / "model-routes.json").write_text(
        json.dumps(
            {
                "paid": {
                    "name": "deepseek-v4.1-flash",
                    "port": 19439,
                    "api_key_file": "/run/secrets/paid.key",
                },
                "mistral": {"name": "mistral-5-nano", "port": 18821},
                "muse": {"name": "muse-glimmer-1.5", "port": 18822},
            }
        )
    )
    write_routing(
        install.PRIVATE,
        {
            "enabled": True,
            "local": {
                "mistral-5-nano-pooled": "http://192.168.5.2:18821/v1",
                "muse-glimmer-15-pooled": "http://192.168.5.2:18822/v1",
            },
        },
    )
    output, forward = split_chains(render(monkeypatch, policy=policy))
    assert "oifname @uplinks ip daddr 192.168.5.2 tcp dport 18821 return" in output
    assert "oifname @uplinks ip daddr 192.168.5.2 tcp dport 18822 return" in output
    assert "19439" not in output
    assert "19439" in forward


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"enabled": False, "local": {"m": "http://192.168.5.2:18821/v1"}},
        "{not-json",
    ],
)
def test_disabled_or_missing_routing_adds_no_output_model_rules(
    guest, monkeypatch, payload
):
    stage(monkeypatch, guest)
    if isinstance(payload, str):
        target = install.PRIVATE / "delivery" / "routing.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload)
    elif payload is not None:
        write_routing(install.PRIVATE, payload)
    output, _ = split_chains(render(monkeypatch, policy=install.OFFLINE))
    assert "18821" not in output


def test_doctor_accepts_live_table_with_local_probe_output_rules(guest, monkeypatch):
    stage(monkeypatch, guest)
    write_routing(
        install.PRIVATE,
        {
            "enabled": True,
            "local": {"mistral": "http://192.168.5.2:18821/v1"},
        },
    )
    rendered = render(monkeypatch, policy=install.OFFLINE)
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: rendered)
    results = doctor_checks.network_results(install.PRIVATE)
    assert results[0].ok is True


def test_delivery_apply_clears_routing_json_when_disabled_or_waiting(
    tmp_path, monkeypatch
):
    staged = tmp_path / "delivery" / "routing.json"
    write_routing(
        tmp_path, {"enabled": True, "local": {"m": "http://192.168.5.2:18821/v1"}}
    )
    monkeypatch.setattr(delivery, "disable", lambda _dir: None)
    monkeypatch.setattr(delivery, "apply_merge", lambda *_args: "disabled")
    assert (
        delivery.apply({"enabled": False}, tmp_path, directory=tmp_path / "units")
        == "disabled"
    )
    assert not staged.exists()

    write_routing(
        tmp_path, {"enabled": True, "local": {"m": "http://192.168.5.2:18821/v1"}}
    )
    monkeypatch.setattr(delivery, "credentials", lambda *_args, **_kw: None)
    assert delivery.apply(
        {"enabled": True}, tmp_path, directory=tmp_path / "units"
    ).startswith("waiting")
    assert not staged.exists()


def test_delivery_apply_guest_rewrites_firewall_when_local_probes_change(
    tmp_path, monkeypatch
):
    rewrites: list[Path] = []
    monkeypatch.setattr(install, "rewrite_firewall", rewrites.append)
    monkeypatch.setattr(delivery, "route_pools", lambda *_args: [])

    def stage_one(*_args, **_kw):
        write_routing(
            tmp_path,
            {"enabled": True, "local": {"m": "http://192.168.5.2:18821/v1"}},
        )
        return "enabled"

    monkeypatch.setattr(delivery, "apply_from_inventory", stage_one)
    delivery.apply_guest({"delivery": {"enabled": True}}, tmp_path, {})
    assert rewrites == [tmp_path]

    # Unchanged local probe set does not rewrite the firewall again.
    delivery.apply_guest({"delivery": {"enabled": True}}, tmp_path, {})
    assert rewrites == [tmp_path]
