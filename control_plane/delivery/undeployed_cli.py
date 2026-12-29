"""CLI for merged-but-undeployed inventory.

Gathers merged commits and ancestry from a local git checkout (running
refs given by the operator) and prints the inventory. Read-only: it
never deploys or opens a release.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from control_plane.delivery.undeployed_build import build_report, render_report
from control_plane.delivery.undeployed_git import (
    _build_cli_target,
    _parse_name_value,
    collect_commits,
)
from control_plane.delivery.undeployed_report import _previous_map


def _load_overlay_list(path: Path, required_key: str) -> dict[str, dict[str, Any]]:
    """Load a JSON list of overlay dicts, rejecting malformed or keyless entries."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{path} must contain a JSON list")
    out: dict[str, dict[str, Any]] = {}
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"{path}[{index}] must be a JSON object")
        value = entry.get(required_key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{path}[{index}] is missing required {required_key!r}")
        out[value.strip()] = entry
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--branch", default="main")
    parser.add_argument(
        "--target",
        action="append",
        default=[],
        metavar="NAME=RUNNING_REF",
        help="repeatable; running ref the operator knows for a target",
    )
    parser.add_argument(
        "--release",
        action="append",
        default=[],
        metavar="NAME=RELEASE_SHA",
        help="repeatable; release artifact sha for a target",
    )
    parser.add_argument(
        "--targets-json",
        type=Path,
        help="JSON list of target dicts (holds, provenance)",
    )
    parser.add_argument(
        "--commits-json",
        type=Path,
        help="JSON list of commit overlays by sha (owner/effects/gates)",
    )
    parser.add_argument("--previous-assessment-json", type=Path)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def main(argv: list[str] | None = None) -> int:  # noqa: C901, PLR0912 -- CLI wiring only, collection helpers above
    args = _build_parser().parse_args(argv)
    warnings: list[str] = []
    overlay_targets: dict[str, dict[str, Any]] = {}
    overlay_commits: dict[str, dict[str, Any]] = {}
    for label, path, key_name, dest in (
        ("targets", args.targets_json, "name", overlay_targets),
        ("commits", args.commits_json, "sha", overlay_commits),
    ):
        if not path:
            continue
        try:
            dest.update(_load_overlay_list(path, key_name))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            print(f"error: cannot use {label} overlay: {exc}", file=sys.stderr)
            return 2
    commits = collect_commits(args.repo, args.branch)
    commits_unknown = commits is None
    if commits is None:
        warnings.append(
            f"could not read git log for branch {args.branch!r} in {args.repo}; merged commits unknown"
        )
        commits = []
    for commit in commits:
        overlay = overlay_commits.pop(commit["sha"], None)
        if overlay:
            commit.update({k: v for k, v in overlay.items() if k != "sha"})
    if overlay_commits:
        warnings.append(
            f"{len(overlay_commits)} commit overlay(s) matched no merged commit"
        )
    releases = _parse_name_value(args.release)
    target_refs = _parse_name_value(args.target)
    seen = []
    for name in [*target_refs, *releases, *overlay_targets]:
        if name and name not in seen:
            seen.append(name)
    targets = [
        _build_cli_target(
            args.repo,
            name,
            overlay_targets.get(name, {}),
            target_refs.get(name, ""),
            releases.get(name, ""),
            args.branch,
            warnings,
        )
        for name in seen
    ]
    if not targets:
        warnings.append("no targets given; pass --target NAME=RUNNING_REF")
    previous = None
    if args.previous_assessment_json:
        try:
            previous = json.loads(args.previous_assessment_json.read_text())
            _previous_map(previous)  # reject unrecognised input, do not ignore it
        except (OSError, ValueError) as exc:
            print(f"error: cannot use previous assessment: {exc}", file=sys.stderr)
            return 2
    report = build_report(
        targets, commits, previous_assessment=previous, commits_unknown=commits_unknown
    )
    if warnings:
        report["collection_warnings"] = warnings
    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_report(report))
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
    return 0
