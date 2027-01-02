"""Site-scoped Docker Compose project names and safe legacy migration helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

LEGACY_MARKER_NAME = ".legacy-compose-migration"
PAPERCLIP_VOLUMES = ("pgdata", "paperclip")
_PROJECT_COMPONENTS = frozenset({"paperclip", "hermes", "tls", "hire"})
# Short local daemon metadata timeout so a wedged Docker socket fails fast
# instead of hanging `campo host apply` indefinitely.
_DOCKER_TIMEOUT_SECONDS = 15


def compose_project_name(host_name: str, component: str) -> str:
    """Return a Docker Compose project name scoped to one connected-host site."""
    if component not in _PROJECT_COMPONENTS:
        raise ValueError(f"Unknown Compose component: {component!r}")
    slug = re.sub(r"[^a-z0-9_-]+", "-", host_name.strip().lower()).strip("-_")
    if not slug:
        raise ValueError(f"Cannot derive Compose project name from {host_name!r}")
    return f"campo-{slug}-{component}"


def _load_compose_yaml(compose_path: Path) -> dict[str, Any] | None:
    if not compose_path.exists() and not compose_path.is_symlink():
        return None
    if compose_path.is_symlink() or not compose_path.is_file():
        raise RuntimeError(
            f"Cannot inspect existing Compose file {compose_path} before upgrading."
        )
    try:
        loaded = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(
            f"Cannot inspect existing Compose file {compose_path} before upgrading: "
            f"{exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise RuntimeError(
            f"Cannot inspect existing Compose file {compose_path} before upgrading: "
            "expected a YAML mapping."
        )
    return loaded


def _legacy_config_matches(config_files: str, compose_path: Path) -> bool:
    candidates = {str(compose_path), str(compose_path.resolve())}
    entries = {part.strip() for part in config_files.split(",") if part.strip()}
    return bool(candidates & entries)


def _legacy_project_has_foreign_owner(
    docker: str, legacy_project: str, compose_path: Path
) -> bool:
    listed = subprocess.run(  # noqa: S603 -- fixed docker ps command
        [
            docker,
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={legacy_project}",
        ],
        capture_output=True,
        text=True,
        timeout=_DOCKER_TIMEOUT_SECONDS,
        check=False,
    )
    if listed.returncode != 0:
        raise RuntimeError(
            f"Cannot check legacy Compose project {legacy_project}: "
            f"{listed.stderr.strip() or 'docker ps failed'}"
        )
    ids = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    if not ids:
        return False
    inspected = subprocess.run(  # noqa: S603 -- fixed docker inspect command
        [
            docker,
            "inspect",
            "--format",
            '{{index .Config.Labels "com.docker.compose.project.config_files"}}',
            *ids,
        ],
        capture_output=True,
        text=True,
        timeout=_DOCKER_TIMEOUT_SECONDS,
        check=False,
    )
    if inspected.returncode != 0:
        raise RuntimeError(
            f"Cannot inspect legacy Compose containers for {legacy_project}: "
            f"{inspected.stderr.strip() or 'docker inspect failed'}"
        )
    return any(
        not _legacy_config_matches(line, compose_path)
        for line in inspected.stdout.splitlines()
    )


def _docker_volume_exists(docker: str, volume_name: str) -> bool:
    result = subprocess.run(  # noqa: S603 -- fixed docker volume inspect command
        [docker, "volume", "inspect", volume_name],
        capture_output=True,
        text=True,
        timeout=_DOCKER_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode == 0:
        return True
    detail = f"{result.stderr} {result.stdout}".lower()
    if "no such volume" in detail:
        return False
    raise RuntimeError(
        f"Cannot inspect Docker volume {volume_name}: "
        f"{result.stderr.strip() or 'docker volume inspect failed'}"
    )


def detect_legacy_paperclip_volumes(compose_path: Path) -> frozenset[str]:
    """Preserve legacy unprefixed Paperclip volumes for pre-#547 sites on upgrade."""
    existing = _load_compose_yaml(compose_path)
    if existing is None:
        return frozenset()
    volumes = existing.get("volumes")
    if isinstance(volumes, dict):
        preserved = {
            vol
            for vol in PAPERCLIP_VOLUMES
            if isinstance(volumes.get(vol), dict)
            and volumes[vol].get("external") is True
            and volumes[vol].get("name") == f"paperclip_{vol}"
        }
        if preserved:
            return frozenset(preserved)
    # Already migrated with a site-scoped name and no external legacy volumes.
    if existing.get("name"):
        return frozenset()
    # Fail closed on legacy files: silently returning empty would overwrite
    # compose.yaml with a site-scoped name and detach legacy volumes forever.
    docker = shutil.which("docker")
    if not docker:
        raise RuntimeError(
            "Docker is required to inspect legacy Paperclip volumes before "
            f"upgrading {compose_path}."
        )
    legacy_project = compose_path.parent.name
    try:
        if _legacy_project_has_foreign_owner(docker, legacy_project, compose_path):
            return frozenset()
        return frozenset(
            vol
            for vol in PAPERCLIP_VOLUMES
            if _docker_volume_exists(docker, f"paperclip_{vol}")
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            "Docker failed while inspecting legacy Paperclip volumes before "
            f"upgrading {compose_path}: {exc}"
        ) from exc


def mark_legacy_compose_if_needed(compose_path: Path) -> bool:
    """Record a migration marker before overwriting an unprefixed compose.yaml."""
    existing = _load_compose_yaml(compose_path)
    if existing is None or existing.get("name"):
        return False
    marker = compose_path.with_name(LEGACY_MARKER_NAME)
    marker.write_text(f"{compose_path.parent.name}\n", encoding="utf-8")
    os.chmod(marker, 0o600)
    return True


def _matching_legacy_containers(
    docker: str, legacy_project: str, compose_path: Path
) -> list[str]:
    listed = subprocess.run(  # noqa: S603 -- fixed docker ps command
        [
            docker,
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={legacy_project}",
        ],
        capture_output=True,
        text=True,
        timeout=_DOCKER_TIMEOUT_SECONDS,
        check=False,
    )
    if listed.returncode != 0:
        raise RuntimeError(
            f"Failed to list legacy Compose containers for {legacy_project}: "
            f"{listed.stderr.strip()}"
        )
    ids = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    if not ids:
        return []
    inspected = subprocess.run(  # noqa: S603 -- fixed docker inspect command
        [
            docker,
            "inspect",
            "--format",
            '{{.Id}} {{index .Config.Labels "com.docker.compose.project.config_files"}}',
            *ids,
        ],
        capture_output=True,
        text=True,
        timeout=_DOCKER_TIMEOUT_SECONDS,
        check=False,
    )
    if inspected.returncode != 0:
        raise RuntimeError(
            f"Failed to inspect legacy Compose containers for {legacy_project}: "
            f"{inspected.stderr.strip()}"
        )
    matches: list[str] = []
    for line in inspected.stdout.splitlines():
        cid, _, config_files = line.partition(" ")
        if cid and _legacy_config_matches(config_files, compose_path):
            matches.append(cid)
    return matches


def retire_legacy_containers_if_marked(docker: str, compose_file: str) -> list[str]:
    """Remove only this site's legacy unprefixed containers before starting new ones."""
    compose_path = Path(compose_file)
    marker = compose_path.with_name(LEGACY_MARKER_NAME)
    if not marker.is_file():
        return []
    legacy_project = marker.read_text(encoding="utf-8").strip()
    if not legacy_project:
        marker.unlink(missing_ok=True)
        return []
    removed = _matching_legacy_containers(docker, legacy_project, compose_path)
    if removed:
        subprocess.run(  # noqa: S603 -- fixed docker rm command, never removes volumes
            [docker, "rm", "-f", *removed],
            check=True,
        )
    marker.unlink(missing_ok=True)
    return removed


def paperclip_volume_specs(legacy_volumes: frozenset[str]) -> dict[str, dict[str, Any]]:
    """Map Paperclip volumes to legacy external names or fresh site-scoped ones."""
    return {
        vol: (
            {"name": f"paperclip_{vol}", "external": True}
            if vol in legacy_volumes
            else {}
        )
        for vol in PAPERCLIP_VOLUMES
    }


def write_compose_yaml(compose_path: Path, data: dict[str, Any]) -> None:
    """Mark any legacy unprefixed Compose file before writing the site-scoped copy."""
    mark_legacy_compose_if_needed(compose_path)
    compose_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
