"""Tests for shared systemd service and timer rendering helpers."""

from collections.abc import Callable

import pytest

from control_plane.systemd import (
    ServiceSpec,
    TimerSpec,
    render_service,
    render_timer,
    render_unit,
)


def test_render_service_renders_all_fields_and_install_section() -> None:
    text = render_service(
        ServiceSpec(
            description="Campo worker",
            service_type="simple",
            after=("network-online.target", "docker.service"),
            requires=("docker.service",),
            user="campo",
            working_directory="/opt/campo",
            environment=(("HOME", "/opt/campo"), ("PORT", "8080")),
            environment_files=("/etc/campo.env", "-/etc/optional.env"),
            exec_start="/usr/bin/env hermes gateway run",
            state_directory="campo-worker",
            state_directory_mode="0700",
            umask="0077",
            no_new_privileges="true",
            private_tmp="yes",
            restart="on-failure",
            restart_sec=5,
            wanted_by="default.target",
        )
    )
    assert "[Unit]\nDescription=Campo worker\n" in text
    assert "After=network-online.target docker.service\n" in text
    assert "Requires=docker.service\n" in text
    assert "[Service]\nType=simple\nUser=campo\nWorkingDirectory=/opt/campo\n" in text
    assert "Environment=HOME=/opt/campo\nEnvironment=PORT=8080\n" in text
    assert (
        "EnvironmentFile=/etc/campo.env\nEnvironmentFile=-/etc/optional.env\n" in text
    )
    assert "ExecStart=/usr/bin/env hermes gateway run\n" in text
    assert "StateDirectory=campo-worker\nStateDirectoryMode=0700\nUMask=0077\n" in text
    assert "NoNewPrivileges=true\nPrivateTmp=yes\nRestart=on-failure\n" in text
    assert "RestartSec=5\n\n[Install]\nWantedBy=default.target\n" in text


def test_render_service_omits_optional_sections_when_unset() -> None:
    text = render_service(
        ServiceSpec(
            description="Oneshot",
            service_type=None,
            exec_start="/usr/bin/true",
        )
    )
    assert "Type=" not in text
    assert "[Install]" not in text
    assert text.endswith("ExecStart=/usr/bin/true\n")


def test_render_timer_renders_timer_and_install_sections() -> None:
    text = render_timer(
        TimerSpec(
            description="Periodic check",
            unit="check.service",
            on_boot_sec="2min",
            on_active_sec="1s",
            on_unit_active_sec="15min",
            accuracy_sec="1s",
            randomized_delay_sec="20s",
            persistent=True,
        )
    )
    assert "[Unit]\nDescription=Periodic check\n\n[Timer]\n" in text
    assert "OnBootSec=2min\nOnActiveSec=1s\nOnUnitActiveSec=15min\n" in text
    assert "AccuracySec=1s\nRandomizedDelaySec=20s\nPersistent=true\n" in text
    assert "Unit=check.service\n\n[Install]\nWantedBy=timers.target\n" in text


@pytest.mark.parametrize(
    ("bad_field", "value"),
    [
        ("description", "bad\nExecStart=/bin/id"),
        ("exec_start", "/bin/true\r\nKillMode=none"),
        ("section", "Service]\n[Install"),
    ],
)
def test_render_unit_rejects_multiline_values(bad_field: str, value: str) -> None:
    calls: dict[str, Callable[[], str]] = {
        "section": lambda: render_unit([(value, [("Key", "val")])]),
        "description": lambda: render_service(
            ServiceSpec(description=value, exec_start="/bin/true")
        ),
        "exec_start": lambda: render_service(
            ServiceSpec(description="ok", exec_start=value)
        ),
    }
    call = calls[bad_field]
    with pytest.raises(ValueError, match="single line"):
        call()


def test_render_service_quotes_environment_values_safely() -> None:
    text = render_service(
        ServiceSpec(
            description="Quoted env",
            exec_start="/usr/bin/true",
            environment=(
                ("PLAIN", "simple"),
                ("SPACED", "Jane Doe"),
                ("SINGLE", "O'Brien"),
                ("DOUBLE", 'say "hi"'),
                ("SLASH", r"a\b"),
            ),
        )
    )
    assert "Environment=PLAIN=simple\n" in text
    assert 'Environment="SPACED=Jane Doe"\n' in text
    assert 'Environment="SINGLE=O\'Brien"\n' in text
    assert 'Environment="DOUBLE=say \\"hi\\""\n' in text
    assert 'Environment="SLASH=a\\\\b"\n' in text
