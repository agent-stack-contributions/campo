"""Render recurring quality/cost scorecard units, HTML views, and landing page."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.advisory.scorecard import aggregate, render_table
from control_plane.common.constants import CheckResult
from control_plane.common.yaml_io import atomic_write_text
from control_plane.host.git_ca import bundle_path
from control_plane.host.scorecard_html import render_landing_html, render_scorecard_html
from control_plane.systemd import ServiceSpec, TimerSpec, render_service, render_timer

if TYPE_CHECKING:
    from control_plane.host.config import DeliveryConfig, GitProviderConfig, HostConfig
    from control_plane.host.paperclip_tools import PaperclipConfig

# 15 minutes balances fresh per-agent acceptance/cost numbers against GitHub API
# rate limits and Paperclip run-history read load; below 5 min risks unnecessary
# polling on quiet repos, while above 24 hours makes scorecards stale.
DEFAULT_SCORECARD_INTERVAL_MINUTES = 15
MIN_SCORECARD_INTERVAL_MINUTES = 5
MAX_SCORECARD_INTERVAL_MINUTES = 1440

SCORECARD_KEYS = frozenset(
    {"enabled", "company_id", "interval_minutes", "env_file", "output_dir"}
)


@dataclass(frozen=True)
class ScorecardConfig:
    """Host-level automated quality and marginal-cost scorecard settings."""

    enabled: bool = False
    company_id: str = ""
    interval_minutes: int = DEFAULT_SCORECARD_INTERVAL_MINUTES
    env_file: Path | None = None
    output_dir: Path | None = None


def _mapping(value: Any, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def _resolve_path(raw_value: Any, base_dir: Path, label: str) -> Path:
    raw = _text(raw_value, label)
    resolved = Path(raw).expanduser()
    return resolved if resolved.is_absolute() else (base_dir / resolved).resolve()


def parse_scorecard_config(
    raw: Any,
    base_dir: Path,
    *,
    paperclip: PaperclipConfig,
    git_provider: GitProviderConfig,
    delivery: DeliveryConfig,
) -> ScorecardConfig:
    """Parse optional `scorecard:` settings, defaulting enabled when configured."""
    data = {} if raw is None else _mapping(raw, SCORECARD_KEYS, "scorecard")
    company_id = (
        _text(data["company_id"], "scorecard.company_id")
        if "company_id" in data and data["company_id"] is not None
        else (delivery.company_id or paperclip.company_id or "")
    )
    if "enabled" in data:
        enabled = data["enabled"]
        if type(enabled) is not bool:
            raise ValueError("scorecard.enabled must be true or false")
    else:
        enabled = (
            git_provider.kind != "none"
            and bool(company_id)
            and bool(git_provider.repository)
        )
    if not enabled:
        return ScorecardConfig(enabled=False)
    if not company_id:
        raise ValueError(
            "scorecard.company_id must be a non-empty string (or set paperclip.company_id)"
        )
    if git_provider.kind == "none" or not git_provider.repository:
        raise ValueError("scorecard.enabled requires git_provider.kind and repository")
    interval = data.get("interval_minutes", DEFAULT_SCORECARD_INTERVAL_MINUTES)
    if (
        type(interval) is not int
        or not MIN_SCORECARD_INTERVAL_MINUTES
        <= interval
        <= MAX_SCORECARD_INTERVAL_MINUTES
    ):
        raise ValueError(
            "scorecard.interval_minutes must be an integer between "
            f"{MIN_SCORECARD_INTERVAL_MINUTES} and {MAX_SCORECARD_INTERVAL_MINUTES}"
        )
    env_file = (
        _resolve_path(data["env_file"], base_dir, "scorecard.env_file")
        if "env_file" in data
        else delivery.env_file
    )
    output_dir = (
        _resolve_path(data["output_dir"], base_dir, "scorecard.output_dir")
        if "output_dir" in data
        else None
    )
    return ScorecardConfig(
        enabled=True,
        company_id=company_id,
        interval_minutes=interval,
        env_file=env_file,
        output_dir=output_dir,
    )


def scorecard_output_dir(config: HostConfig) -> Path:
    """Return the directory holding rendered HTML/JSON scorecard files."""
    if config.scorecard.output_dir is not None:
        return config.scorecard.output_dir
    return config.state_dir / "web"


def scorecard_service_name(host_name: str) -> str:
    return f"campo-scorecard-{host_name}.service"


def scorecard_timer_name(host_name: str) -> str:
    return f"campo-scorecard-{host_name}.timer"


def _python_executable(repo_root: Path) -> str:
    venv_python = repo_root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable or "/usr/bin/python3"


def scorecard_service_unit(config: HostConfig, repo_root: Path) -> str:
    """Render a oneshot user systemd service refreshing host scorecard artifacts."""
    sc = config.scorecard
    gp = config.git_provider
    out_dir = scorecard_output_dir(config)
    python_bin = _python_executable(repo_root)
    argv = [
        python_bin,
        "-m",
        "control_plane.host.scorecard",
        "--paperclip-url",
        f"http://127.0.0.1:{config.paperclip.port}",
        "--company-id",
        sc.company_id,
        "--git-provider",
        gp.kind,
        "--git-url",
        gp.url,
        "--repository",
        gp.repository,
        "--output-dir",
        str(out_dir),
        "--snapshot-dir",
        str(config.state_dir),
        "--host-name",
        config.name,
        "--public-paperclip-url",
        config.paperclip.public_url,
    ]
    if config.zulip.enabled and config.zulip.url:
        argv.extend(["--public-zulip-url", config.zulip.url])
    if gp.ca_file:
        argv.extend(["--git-ca-file", str(bundle_path(config))])
    if gp.token_file is not None:
        argv.extend(["--git-token-file", str(gp.token_file)])
    # Fail fast in systemd if an explicitly configured env file is missing,
    # matching `doctor_scorecard`'s strict check instead of silently skipping it.
    env_files = (str(sc.env_file),) if sc.env_file is not None else ()
    return render_service(
        ServiceSpec(
            description=f"Refresh Campo quality and cost scorecard ({config.name})",
            after=("network-online.target",),
            working_directory=repo_root,
            environment=(),
            environment_files=env_files,
            exec_start=shlex.join(argv),
        )
    )


def scorecard_timer_unit(config: HostConfig) -> str:
    """Render a user systemd timer refreshing scorecard artifacts periodically."""
    interval = config.scorecard.interval_minutes
    # Wait two minutes after boot so Paperclip finishes starting before collecting.
    return render_timer(
        TimerSpec(
            description=f"Refresh Campo scorecard every {interval} min ({config.name})",
            unit=scorecard_service_name(config.name),
            on_active_sec="2min",
            on_unit_active_sec=f"{interval}min",
        )
    )


def write_initial_web_assets(config: HostConfig) -> Path:
    """Write `index.html` and placeholder scorecard files when absent."""
    out_dir = scorecard_output_dir(config)
    out_dir.mkdir(parents=True, exist_ok=True)
    # Older installs published private files beside the public pages.
    for path in (
        out_dir / "score-snapshot.json",
        out_dir / "score-snapshot.lock",
        *out_dir.glob("score-snapshot.json.tmp-*"),
    ):
        path.unlink(missing_ok=True)
    atomic_write_text(out_dir / "index.html", render_landing_html(config), mode=0o644)
    score_json = out_dir / "scorecard.json"
    if not score_json.exists():
        empty: dict[str, Any] = {
            "schema": "campo-scorecard/1",
            "as_of": None,
            "by_identity": [],
            "by_model": [],
        }
        atomic_write_text(
            score_json, json.dumps(empty, indent=2, sort_keys=True) + "\n", mode=0o644
        )
        atomic_write_text(out_dir / "scorecard.txt", "No scorecard rows.\n", mode=0o644)
    # Refresh both HTML paths on upgrade without resetting the last collection.
    _write_pages(
        out_dir,
        json.loads(score_json.read_text(encoding="utf-8")),
        host_name=config.name,
        paperclip_url=config.paperclip.public_url,
        zulip_url=config.zulip.url if config.zulip.enabled else "",
    )
    return out_dir


def write_scorecard_outputs(
    output_dir: Path,
    scorecard: dict[str, Any],
    *,
    host_name: str,
    paperclip_url: str = "",
    zulip_url: str = "",
) -> None:
    """Atomically write `scorecard.json`, `scorecard.txt`, and `scorecard.html`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        output_dir / "scorecard.json",
        json.dumps(scorecard, indent=2, sort_keys=True, allow_nan=False) + "\n",
        mode=0o644,
    )
    atomic_write_text(
        output_dir / "scorecard.txt", render_table(scorecard) + "\n", mode=0o644
    )
    _write_pages(
        output_dir,
        scorecard,
        host_name=host_name,
        paperclip_url=paperclip_url,
        zulip_url=zulip_url,
    )


def _write_pages(directory: Path, scorecard: dict[str, Any], **links: str) -> None:
    # Static servers resolve /scorecard via a directory index. Keep old bookmarks.
    for path in (Path("scorecard.html"), Path("scorecard/index.html")):
        page = render_scorecard_html(scorecard, nested=len(path.parts) > 1, **links)
        atomic_write_text(directory / path, page, mode=0o644)


def refresh_scorecard(args: argparse.Namespace) -> dict[str, Any]:
    """Run `control_plane.advisory.collect` and write JSON/TXT/HTML outputs."""
    out_dir: Path = args.output_dir
    snapshot_dir: Path = args.snapshot_dir or out_dir.parent
    if snapshot_dir.resolve().is_relative_to(out_dir.resolve()):
        raise ValueError(
            "Keep the private snapshot outside the scorecard web directory"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    as_of = datetime.now(UTC)
    # Keep raw trace bundles in a private temp dir so serving `out_dir` never
    # exposes full issue/comment/run payloads beyond the scorecard artifacts.
    with tempfile.TemporaryDirectory(prefix="campo-scorecard-") as tmp:
        bundles_path = Path(tmp) / "bundles.json"
        cmd = [
            sys.executable,
            "-m",
            "control_plane.advisory.collect",
            "--paperclip-url",
            args.paperclip_url,
            "--company-id",
            args.company_id,
            "--git-provider",
            args.git_provider,
            "--git-url",
            args.git_url,
            "--repository",
            args.repository,
            "--out",
            str(bundles_path),
            "--publish-scores",
            tmp,
            "--as-of",
            as_of.isoformat(),
            "--format",
            "json",
        ]
        if args.git_ca_file:
            cmd.extend(["--git-ca-file", args.git_ca_file])
        if args.git_token_file is not None:
            cmd.extend(["--git-token-file", str(args.git_token_file)])
        subprocess.run(cmd, check=True)  # noqa: S603 -- fixed module invocation
        bundles = json.loads(
            bundles_path.read_text(encoding="utf-8"), parse_float=Decimal
        )
        scorecard = aggregate(bundles, as_of=as_of)
        # Only for manual inspection. The router reads its own copy in delivery/.
        snapshot = Path(tmp) / "score-snapshot.json"
        if snapshot.is_file():
            atomic_write_text(
                snapshot_dir / snapshot.name,
                snapshot.read_text(encoding="utf-8"),
                mode=0o600,
            )
    write_scorecard_outputs(
        out_dir,
        scorecard,
        host_name=args.host_name,
        paperclip_url=args.public_paperclip_url,
        zulip_url=args.public_zulip_url,
    )
    return scorecard


def doctor_scorecard(config: HostConfig) -> list[CheckResult]:
    """Verify scorecard env file (if set) and initialized output JSON."""
    if not config.scorecard.enabled:
        return []
    checks: list[CheckResult] = []
    if config.scorecard.env_file is not None:
        sc_env_ok = config.scorecard.env_file.is_file()
        checks.append(
            CheckResult(
                "scorecard",
                f"env file ({config.scorecard.env_file.name})",
                sc_env_ok,
                "present" if sc_env_ok else f"missing ({config.scorecard.env_file})",
                "" if sc_env_ok else "Create the 0600 env file with API tokens.",
            )
        )
    out_dir = scorecard_output_dir(config)
    out_ok = (out_dir / "scorecard.json").is_file()
    checks.append(
        CheckResult(
            "scorecard",
            f"output ({out_dir})",
            out_ok,
            "ready" if out_ok else f"missing ({out_dir / 'scorecard.json'})",
            "" if out_ok else "Run `campo host apply` to initialize scorecard files.",
        )
    )
    return checks


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m control_plane.host.scorecard",
        description="Collect and render connected-host quality and cost scorecards.",
    )
    parser.add_argument("--paperclip-url", required=True)
    parser.add_argument("--company-id", required=True)
    parser.add_argument("--git-provider", required=True)
    parser.add_argument("--git-ca-file")
    parser.add_argument("--git-url", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        help="Private directory outside --output-dir (default: its parent). "
        "The run stops with an error if this is the web directory or inside it.",
    )
    parser.add_argument("--host-name", required=True)
    parser.add_argument("--public-paperclip-url", default="")
    parser.add_argument("--public-zulip-url", default="")
    parser.add_argument("--git-token-file", type=Path, default=None)
    args = parser.parse_args(argv)
    refresh_scorecard(args)


if __name__ == "__main__":  # pragma: no cover
    main()
