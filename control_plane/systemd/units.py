"""Shared systemd service and timer unit rendering helpers."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ServiceSpec:  # pylint: disable=too-many-instance-attributes
    """Declarative fields for a `[Unit]` / `[Service]` / `[Install]` file."""

    description: str
    exec_start: str
    service_type: str | None = "oneshot"
    after: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    working_directory: str | Path | None = None
    user: str | None = None
    environment: tuple[tuple[str, str], ...] = ()
    environment_files: tuple[str, ...] = ()
    state_directory: str | None = None
    state_directory_mode: str | None = None
    umask: str | None = None
    no_new_privileges: str | None = None
    private_tmp: str | None = None
    restart: str | None = None
    restart_sec: int | str | None = None
    wanted_by: str | None = None


@dataclass(frozen=True)
class TimerSpec:  # pylint: disable=too-many-instance-attributes
    """Declarative fields for a systemd `.timer` unit.

    `on_active_sec` is required and counts from the start of the timer. `OnBootSec` and
    `Persistent` are left out on purpose. `campo sandbox apply` can start a timer long
    after the boot. If systemd then also remembers an earlier run, which is all that
    `Persistent` does without `OnCalendar`, it skips the first run. `OnUnitActiveSec`
    waits for that run forever, while the timer still shows as active.
    """

    description: str
    unit: str
    on_active_sec: str
    on_unit_active_sec: str
    accuracy_sec: str | None = None
    randomized_delay_sec: str | None = None
    wanted_by: str = "timers.target"


def _single_line(value: str, label: str) -> str:
    if any(ch in value for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return value


def render_unit(
    sections: Sequence[tuple[str, Sequence[tuple[str, str]]]],
) -> str:
    """Render INI-style systemd unit sections, validating single-line entries."""
    blocks: list[str] = []
    for section, pairs in sections:
        if not pairs:
            continue
        sec_name = _single_line(section, "systemd section")
        lines = [f"[{sec_name}]"]
        for key, value in pairs:
            clean_key = _single_line(key, f"{sec_name} key")
            clean_val = _single_line(value, f"{sec_name}.{clean_key}")
            lines.append(f"{clean_key}={clean_val}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def _optional_pairs(
    pairs: Sequence[tuple[str, object | None]],
) -> list[tuple[str, str]]:
    return [(key, str(value)) for key, value in pairs if value is not None]


def render_service(spec: ServiceSpec) -> str:
    """Render a systemd `.service` unit from a `ServiceSpec`."""
    unit_pairs = _optional_pairs(
        [
            ("Description", spec.description),
            ("After", " ".join(spec.after) if spec.after else None),
            ("Requires", " ".join(spec.requires) if spec.requires else None),
        ]
    )
    service_pairs: list[tuple[str, str]] = _optional_pairs(
        [
            ("Type", spec.service_type),
            ("User", spec.user),
            ("WorkingDirectory", spec.working_directory),
        ]
    )
    for env_key, env_val in spec.environment:
        clean_key = _single_line(env_key, "Environment key")
        clean_val = _single_line(env_val, f"Environment.{clean_key}")
        # Systemd splits unquoted Environment= assignments on whitespace; quote
        # values containing spaces, single/double quotes, or backslashes so
        # multi-word or punctuated entries (such as GIT_AUTHOR_NAME) stay intact.
        if any(ch.isspace() or ch in ('"', "'", "\\") for ch in clean_val):
            escaped = clean_val.replace("\\", "\\\\").replace('"', '\\"')
            service_pairs.append(("Environment", f'"{clean_key}={escaped}"'))
        else:
            service_pairs.append(("Environment", f"{clean_key}={clean_val}"))
    for env_file in spec.environment_files:
        service_pairs.append(("EnvironmentFile", env_file))
    service_pairs.append(("ExecStart", spec.exec_start))
    service_pairs.extend(
        _optional_pairs(
            [
                ("StateDirectory", spec.state_directory),
                ("StateDirectoryMode", spec.state_directory_mode),
                ("UMask", spec.umask),
                ("NoNewPrivileges", spec.no_new_privileges),
                ("PrivateTmp", spec.private_tmp),
                ("Restart", spec.restart),
                ("RestartSec", spec.restart_sec),
            ]
        )
    )
    sections: list[tuple[str, Sequence[tuple[str, str]]]] = [
        ("Unit", unit_pairs),
        ("Service", service_pairs),
    ]
    if spec.wanted_by is not None:
        sections.append(("Install", [("WantedBy", spec.wanted_by)]))
    return render_unit(sections)


def render_timer(spec: TimerSpec) -> str:
    """Render a systemd `.timer` unit from a `TimerSpec`."""
    timer_pairs = _optional_pairs(
        [
            ("OnActiveSec", spec.on_active_sec),
            ("OnUnitActiveSec", spec.on_unit_active_sec),
            ("AccuracySec", spec.accuracy_sec),
            ("RandomizedDelaySec", spec.randomized_delay_sec),
            ("Unit", spec.unit),
        ]
    )
    return render_unit(
        [
            ("Unit", [("Description", spec.description)]),
            ("Timer", timer_pairs),
            ("Install", [("WantedBy", spec.wanted_by)]),
        ]
    )
