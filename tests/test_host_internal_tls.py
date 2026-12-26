"""Tests for container-mode private CA and internal nginx TLS proxy."""

from __future__ import annotations

import shutil
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from control_plane.host import cli, config, internal_tls, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _container_host(tmp_path: Path, *, internal_tls_on: bool = True) -> dict[str, Any]:
    return {
        "name": "cloud-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "https://paperclip.example.com"},
        "hermes": {
            "runtime": "container",
            "internal_tls": internal_tls_on,
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {
                        "provider": "claude-subscription-directsdk-experimental",
                        "name": "claude-opus-4-6",
                    },
                },
            ],
        },
    }


def test_ensure_internal_tls_certs_idempotent_and_regenerates_on_new_san(
    tmp_path: Path,
) -> None:
    tls_dir = tmp_path / "tls"
    first = internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=["hermes-tls-proxy", "paperclip"]
    )
    assert stat.S_IMODE(first["ca_key"].stat().st_mode) == 0o600
    assert stat.S_IMODE(first["server_key"].stat().st_mode) == 0o600
    assert stat.S_IMODE(first["ca_cert"].stat().st_mode) == 0o644
    assert stat.S_IMODE(first["server_cert"].stat().st_mode) == 0o644

    ca_bytes = first["ca_cert"].read_bytes()
    leaf_bytes = first["server_cert"].read_bytes()

    # Re-running with same SANs keeps both CA and leaf unchanged.
    internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=["hermes-tls-proxy", "paperclip"]
    )
    assert first["ca_cert"].read_bytes() == ca_bytes
    assert first["server_cert"].read_bytes() == leaf_bytes

    # Adding a new SAN regenerates only the leaf cert while preserving the CA.
    internal_tls.ensure_internal_tls_certs(
        tls_dir,
        host_name="cloud-vm",
        dns_names=["hermes-tls-proxy", "paperclip", "chat.example.com"],
    )
    assert first["ca_cert"].read_bytes() == ca_bytes
    updated_leaf = x509.load_pem_x509_certificate(first["server_cert"].read_bytes())
    san = updated_leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert "chat.example.com" in san.value.get_values_for_type(x509.DNSName)


def test_render_wires_internal_tls_proxy_and_paperclip_ca_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _container_host(tmp_path)
    del raw["hermes"]["internal_tls"]  # verify default True for container runtime
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    assert cfg.hermes.internal_tls is True

    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    assert rendered["internal_hermes_urls"] == {
        "lead": "https://hermes-tls-proxy:8642",
        "reviewer": "https://hermes-tls-proxy:8643",
    }

    pc_compose = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    pc_server = pc_compose["services"]["server"]
    assert (
        pc_server["environment"]["NODE_EXTRA_CA_CERTS"]
        == internal_tls.INTERNAL_CA_MOUNT_PATH
    )
    assert (
        f"{rendered['tls_ca_cert']}:{internal_tls.INTERNAL_CA_MOUNT_PATH}:ro"
        in pc_server["volumes"]
    )

    tls_compose = yaml.safe_load(
        Path(rendered["tls_compose"]).read_text(encoding="utf-8")
    )
    proxy = tls_compose["services"]["hermes-tls-proxy"]
    assert "ports" not in proxy
    assert proxy["image"] == internal_tls.INTERNAL_TLS_PROXY_IMAGE
    assert "no-new-privileges:true" in proxy["security_opt"]

    nginx_conf = (
        internal_tls.internal_tls_dir(cfg.state_dir) / "nginx.conf"
    ).read_text(encoding="utf-8")
    assert "resolver 127.0.0.11 valid=30s ipv6=off;" in nginx_conf
    assert "listen 8642 ssl;" in nginx_conf
    assert "set $upstream http://hermes-lead:8642;" in nginx_conf
    assert "set $upstream http://hermes-reviewer:8643;" in nginx_conf
    assert "proxy_pass $upstream;" in nginx_conf

    first_digest = proxy["labels"][internal_tls.TLS_CONFIG_DIGEST_LABEL]
    assert len(first_digest) == 64

    # Adding a profile changes the config digest label so Compose recreates the proxy.
    raw["hermes"]["profiles"].append(
        {
            "id": "qa",
            "name": "QA",
            "role": "reviewer",
            "port": 8644,
            "model": {"provider": "openai-codex", "name": "gpt-5.4"},
        }
    )
    cfg2 = config.load(_write_yaml(tmp_path / "host2.yml", raw))
    rendered2 = render.render_all(cfg2, repo_root=REPO_ROOT)
    tls_compose2 = yaml.safe_load(
        Path(rendered2["tls_compose"]).read_text(encoding="utf-8")
    )
    assert (
        tls_compose2["services"]["hermes-tls-proxy"]["labels"][
            internal_tls.TLS_CONFIG_DIGEST_LABEL
        ]
        != first_digest
    )

    # Apply starts Paperclip, Hermes, and internal TLS proxy; doctor checks certs.
    calls: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, check=False: calls.append(list(cmd))
    )
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert [
        "/usr/bin/docker",
        "compose",
        "-f",
        rendered["tls_compose"],
        "up",
        "-d",
        "--wait",
    ] in calls

    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["tls"].ok is True


def test_internal_tls_opt_out_skips_proxy_and_ca(tmp_path: Path) -> None:
    cfg = config.load(
        _write_yaml(
            tmp_path / "off.yml", _container_host(tmp_path, internal_tls_on=False)
        )
    )
    assert cfg.hermes.internal_tls is False
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    assert rendered["tls_compose"] is None
    assert rendered["tls_ca_cert"] is None
    pc_compose = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    assert "NODE_EXTRA_CA_CERTS" not in pc_compose["services"]["server"]["environment"]


def test_ensure_internal_tls_reissues_leaf_on_ca_regen_expiry_and_mismatch(
    tmp_path: Path,
) -> None:
    tls_dir = tmp_path / "tls"
    sans = ["hermes-tls-proxy", "paperclip"]
    first = internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=sans
    )
    orig_leaf = first["server_cert"].read_bytes()

    # Regenerating CA must also re-issue leaf signed by the new CA.
    first["ca_key"].unlink()
    first["ca_cert"].unlink()
    second = internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=sans
    )
    assert second["server_cert"].read_bytes() != orig_leaf
    new_ca = x509.load_pem_x509_certificate(second["ca_cert"].read_bytes())
    new_leaf = x509.load_pem_x509_certificate(second["server_cert"].read_bytes())
    ca_pub = new_ca.public_key()
    assert isinstance(ca_pub, ec.EllipticCurvePublicKey)
    assert new_leaf.signature_hash_algorithm is not None
    ca_pub.verify(
        new_leaf.signature,
        new_leaf.tbs_certificate_bytes,
        ec.ECDSA(new_leaf.signature_hash_algorithm),
    )

    # Leaf signed by an unrelated CA must be re-issued.
    other_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    other_subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Other CA")])
    bad_leaf = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hermes-tls-proxy")])
        )
        .issuer_name(other_subj)
        .public_key(other_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(s) for s in sans]), critical=False
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(other_key, hashes.SHA256())
    )
    bad_bytes = bad_leaf.public_bytes(serialization.Encoding.PEM)
    second["server_cert"].write_bytes(bad_bytes)
    internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=sans
    )
    assert second["server_cert"].read_bytes() != bad_bytes

    # Near-expiry leaf (inside 30-day renewal window) must be re-issued.
    ca_key = serialization.load_pem_private_key(
        second["ca_key"].read_bytes(), password=None
    )
    assert isinstance(ca_key, ec.EllipticCurvePrivateKey)
    exp_leaf = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "hermes-tls-proxy")])
        )
        .issuer_name(new_ca.subject)
        .public_key(other_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=10))
        .not_valid_after(now + timedelta(days=5))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(s) for s in sans]), critical=False
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    exp_bytes = exp_leaf.public_bytes(serialization.Encoding.PEM)
    second["server_cert"].write_bytes(exp_bytes)
    internal_tls.ensure_internal_tls_certs(
        tls_dir, host_name="cloud-vm", dns_names=sans
    )
    assert second["server_cert"].read_bytes() != exp_bytes


def test_doctor_internal_tls_checks_ca_key_mode_and_server_cert(tmp_path: Path) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    tdir = internal_tls.internal_tls_dir(cfg.state_dir)
    internal_tls.ensure_internal_tls_certs(
        tdir, host_name=cfg.name, dns_names=internal_tls.tls_dns_names(cfg)
    )
    assert internal_tls.doctor_internal_tls(cfg)[0].ok is True

    (tdir / "ca.key").chmod(0o644)
    res_mode = internal_tls.doctor_internal_tls(cfg)[0]
    assert res_mode.ok is False
    assert "ca.key mode != 0600" in res_mode.detail

    (tdir / "ca.key").chmod(0o600)
    (tdir / "server.crt").unlink()
    res_cert = internal_tls.doctor_internal_tls(cfg)[0]
    assert res_cert.ok is False
    assert "missing server.crt" in res_cert.detail


def test_proxy_healthcheck_probes_active_tls_ports(tmp_path: Path) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    tls_compose = yaml.safe_load(
        Path(rendered["tls_compose"]).read_text(encoding="utf-8")
    )
    hc_test = tls_compose["services"]["hermes-tls-proxy"]["healthcheck"]["test"]
    assert hc_test[:3] == ["CMD", "sh", "-c"]
    assert "nginx -t" not in " ".join(hc_test)
    assert "nc -z 127.0.0.1 $$p" in hc_test[3]
    assert "8642" in hc_test[3]
    assert "8643" in hc_test[3]


def test_host_runtime_rejects_explicit_internal_tls(tmp_path: Path) -> None:
    raw = _container_host(tmp_path, internal_tls_on=True)
    raw["hermes"]["runtime"] = "host"
    with pytest.raises(ValueError, match=r"hermes\.internal_tls is only supported"):
        config.load(_write_yaml(tmp_path / "bad-host.yml", raw))


def test_ensure_internal_tls_repairs_insecure_key_modes_and_labels_ca_rotation(
    tmp_path: Path,
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    tdir = internal_tls.internal_tls_dir(cfg.state_dir)
    first = internal_tls.ensure_internal_tls_certs(
        tdir, host_name=cfg.name, dns_names=internal_tls.tls_dns_names(cfg)
    )
    orig_leaf = first["server_cert"].read_bytes()
    first["ca_key"].chmod(0o644)
    first["server_key"].chmod(0o644)

    internal_tls.ensure_internal_tls_certs(
        tdir, host_name=cfg.name, dns_names=internal_tls.tls_dns_names(cfg)
    )
    assert stat.S_IMODE(first["ca_key"].stat().st_mode) == 0o600
    assert stat.S_IMODE(first["server_key"].stat().st_mode) == 0o600
    assert first["server_cert"].read_bytes() == orig_leaf

    # Loose ca.key mode must also be repaired when reusing the CA to reissue server.crt.
    first["ca_key"].chmod(0o644)
    first["server_cert"].unlink()
    internal_tls.ensure_internal_tls_certs(
        tdir, host_name=cfg.name, dns_names=internal_tls.tls_dns_names(cfg)
    )
    assert stat.S_IMODE(first["ca_key"].stat().st_mode) == 0o600
    assert first["server_cert"].is_file()

    rendered1 = render.render_all(cfg, repo_root=REPO_ROOT)
    pc1 = yaml.safe_load(
        Path(rendered1["paperclip_compose"]).read_text(encoding="utf-8")
    )
    label1 = pc1["services"]["server"]["labels"][internal_tls.INTERNAL_CA_DIGEST_LABEL]
    assert len(label1) == 64

    first["ca_key"].unlink()
    first["ca_cert"].unlink()
    rendered2 = render.render_all(cfg, repo_root=REPO_ROOT)
    pc2 = yaml.safe_load(
        Path(rendered2["paperclip_compose"]).read_text(encoding="utf-8")
    )
    label2 = pc2["services"]["server"]["labels"][internal_tls.INTERNAL_CA_DIGEST_LABEL]
    assert label2 != label1


@pytest.mark.parametrize("stem", ["ca", "server"])
def test_internal_tls_replaces_mismatched_key_and_cert(
    tmp_path: Path, stem: str
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    tdir = internal_tls.internal_tls_dir(cfg.state_dir)
    sans = internal_tls.tls_dns_names(cfg)
    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)

    # A valid key from another pair, as left by a restore or interrupted write.
    other = ec.generate_private_key(ec.SECP256R1())
    (tdir / f"{stem}.key").write_bytes(
        other.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    broken = internal_tls.doctor_internal_tls(cfg)[0]
    assert broken.ok is False
    assert f"{stem}.key and {stem}.crt" in broken.detail

    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)
    for name in ("ca", "server"):
        key = serialization.load_pem_private_key(
            (tdir / f"{name}.key").read_bytes(), password=None
        )
        cert = x509.load_pem_x509_certificate((tdir / f"{name}.crt").read_bytes())
        assert key.public_key() == cert.public_key()
    assert internal_tls.doctor_internal_tls(cfg)[0].ok is True


@pytest.mark.parametrize("keep", [0, 40], ids=["empty", "truncated"])
@pytest.mark.parametrize("name", ["ca.key", "ca.crt"])
def test_internal_tls_replaces_unreadable_ca(
    tmp_path: Path, name: str, keep: int
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    tdir = internal_tls.internal_tls_dir(cfg.state_dir)
    sans = internal_tls.tls_dns_names(cfg)
    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)
    old_ca = (tdir / "ca.crt").read_bytes()
    old_leaf = (tdir / "server.crt").read_bytes()

    damaged = tdir / name
    damaged.write_bytes(damaged.read_bytes()[:keep])
    broken = internal_tls.doctor_internal_tls(cfg)[0]
    assert broken.ok is False
    assert "ca.key and ca.crt" in broken.detail

    internal_tls.ensure_internal_tls_certs(tdir, host_name=cfg.name, dns_names=sans)
    assert (tdir / "ca.crt").read_bytes() != old_ca
    assert (tdir / "server.crt").read_bytes() != old_leaf
    assert internal_tls.doctor_internal_tls(cfg)[0].ok is True


def test_zulip_proxy_upstream_configures_tls_san_alias_and_port_443(
    tmp_path: Path,
) -> None:
    raw = _container_host(tmp_path)
    zulip_env = tmp_path / "lead-zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=dummy\n", encoding="utf-8")
    zulip_env.chmod(0o600)
    raw["paperclip"] = {"port": 3100, "company_id": "company-1"}
    raw["hermes"]["profiles"][0]["paperclip"] = {"agent_id": "agent-lead"}
    raw["hermes"]["profiles"][0]["zulip"] = {
        "email": "lead-bot@chat.example.com",
        "env_file": str(zulip_env),
    }
    raw["zulip"] = {
        "enabled": True,
        "ingress": "paperclip",
        "url": "https://chat.example.com",
        "proxy_upstream": "http://zulip:80",
    }
    cfg = config.load(_write_yaml(tmp_path / "zulip-tls.yml", raw))
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    tdir = internal_tls.internal_tls_dir(cfg.state_dir)

    nginx_conf = (tdir / "nginx.conf").read_text(encoding="utf-8")
    assert "listen 443 ssl;" in nginx_conf
    assert "server_name chat.example.com;" in nginx_conf
    assert "set $upstream http://zulip:80;" in nginx_conf

    tls_compose = yaml.safe_load(
        Path(rendered["tls_compose"]).read_text(encoding="utf-8")
    )
    aliases = tls_compose["services"]["hermes-tls-proxy"]["networks"]["campo_host"][
        "aliases"
    ]
    assert "chat.example.com" in aliases

    leaf = x509.load_pem_x509_certificate((tdir / "server.crt").read_bytes())
    sans = leaf.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value.get_values_for_type(x509.DNSName)
    assert "chat.example.com" in sans


def test_zulip_proxy_upstream_runtime_tls_and_port_rules(tmp_path: Path) -> None:
    zulip_env = tmp_path / "lead-zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=dummy\n", encoding="utf-8")
    zulip_env.chmod(0o600)

    def _raw(
        *, runtime: str = "container", tls: bool = True, **zulip_over: object
    ) -> dict[str, object]:
        raw = _container_host(tmp_path, internal_tls_on=tls)
        raw["hermes"]["runtime"] = runtime
        if runtime == "host":
            raw["hermes"].pop("internal_tls", None)
        raw["paperclip"] = {"port": 3100, "company_id": "company-1"}
        raw["hermes"]["profiles"][0]["paperclip"] = {"agent_id": "agent-lead"}
        raw["hermes"]["profiles"][0]["zulip"] = {
            "email": "lead-bot@chat.example.com",
            "env_file": str(zulip_env),
        }
        raw["zulip"] = {
            "enabled": True,
            "ingress": "paperclip",
            "url": "https://chat.example.com",
            "proxy_upstream": "http://zulip:80",
            **zulip_over,
        }
        return raw

    for kwargs, match in (
        ({"runtime": "host"}, r"requires hermes\.runtime: 'container'"),
        ({"tls": False}, r"hermes\.internal_tls: true"),
        ({"url": "http://chat.example.com"}, r"requires an https:// zulip\.url"),
        ({"url": "https://chat.example.com:8443"}, "HTTPS port 443"),
        ({"url": "https://192.0.2.10"}, "DNS hostname, not an IP address"),
        ({"url": "https://[2001:db8::1]"}, "DNS hostname, not an IP address"),
        ({"internal_url": "http://zulip:80"}, "cannot be combined"),
    ):
        with pytest.raises(ValueError, match=match):
            config.load(_write_yaml(tmp_path / "bad-proxy.yml", _raw(**kwargs)))

    ok_cfg = config.load(
        _write_yaml(tmp_path / "ok-443.yml", _raw(url="https://chat.example.com:443"))
    )
    assert ok_cfg.zulip.proxy_upstream == "http://zulip:80"
