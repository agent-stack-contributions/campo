"""CLI for merged-but-undeployed inventory.

Gathers merged commits and ancestry from a local git checkout (running
refs given by the operator) and prints the inventory. Read-only: it
never deploys or opens a release.
"""

import argparse
import json
import sys
from pathlib import Path

from control_plane.delivery.undeployed_build import build_report, render_report
from control_plane.delivery.undeployed_git import (
    _build_cli_target,
    _parse_name_value,
    collect_commits,
)
from control_plane.delivery.undeployed_report import _previous_map


def main(argv: list[str] | None = None) -> int:  # noqa: C901, PLR0912 -- CLI wiring only, collection helpers above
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
    args = parser.parse_args(argv)
    warnings, overlay_targets, overlay_commits = [], {}, {}
    if args.targets_json:
        for entry in json.loads(args.targets_json.read_text()):
            overlay_targets[str(entry.get("name") or "")] = entry
    if args.commits_json:
        for entry in json.loads(args.commits_json.read_text()):
            if entry.get("sha"):
                overlay_commits[str(entry["sha"])] = entry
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
