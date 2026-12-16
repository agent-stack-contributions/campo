"""Read-only staffing advisory for bounded Campo code changes."""

import argparse
import json
from pathlib import Path
from typing import Never

from control_plane.advisory.fixture_input import load
from control_plane.advisory.report import Row, report

CHOICE_LABELS = {
    "setup": "Approved setup for a new hire",
    "agent": "Persistent agent for a task",
}


def render_human(result: Row) -> str:
    lines = [
        f"Campo staffing advisory | {result['policy']} | {result['bucket']}",
        f"Snapshot: {result['snapshot']}",
        f"Minimum accepted: {result['minimum_accepted']} | {result['uncertainty']}",
        "MEASURED: no admitted rows; population unknown (not zero outcomes)",
    ]
    for evidence_class in ("MEASURED", "FIXTURE"):
        block = result[evidence_class]
        if block is None:
            continue
        if evidence_class == "FIXTURE":
            lines.extend(
                [
                    "FIXTURE: joining and rendering only; never staffing evidence",
                    f"  Inclusive terminal window: {result['window_start']} to {result['as_of']}",
                ]
            )
            for key in ("manifest", "counts", "setup_catalog", "agent_roster"):
                lines.append(f"  {key}: {json.dumps(block[key], sort_keys=True)}")
        for key, decision in block["decisions"].items():
            title = CHOICE_LABELS[key]
            lines.append(
                f"  {title}: {decision['status']} ({', '.join(decision['reasons'])})"
            )
            for row in decision["candidates"]:
                lines.append(f"    {json.dumps(row, sort_keys=True)}")
        for name, panel in block["costs"].items():
            lines.append(f"  {name} ({panel['label']}): {panel['status']}")
            for receipt in panel["receipts"]:
                lines.append(f"    {json.dumps(receipt, sort_keys=True)}")
        for sample in block.get("samples", []):
            lines.append(f"  Sample: {json.dumps(sample, sort_keys=True)}")
    public = result["PUBLIC"]
    lines.append(
        f"PUBLIC (context only): {public['source']} {public['status']} ({public['reason']})"
    )
    return "\n".join(lines)


class AdvisoryParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Campo advisory: invalid_arguments\n")


def main(argv: list[str]) -> None:
    parser = AdvisoryParser(prog="campo advisory", description=__doc__)
    parser.add_argument("--format", choices=("human", "json"), default="human")
    parser.add_argument(
        "--fixture", type=Path, help="Read a sanitized synthetic fixture file"
    )
    # `--scorecard` renders the per-agent/per-model quality and marginal-cost
    # view from complete trace bundles; it never touches the staffing fixture.
    parser.add_argument(
        "--scorecard",
        type=Path,
        help="Render the scorecard from a JSON list of trace bundles",
    )
    parser.add_argument(
        "--as-of", help="snapshot timestamp with UTC offset (scorecard only)"
    )
    args = parser.parse_args(argv)
    if args.scorecard is not None:
        from control_plane.advisory.scorecard import main as scorecard_main

        argv = [str(args.scorecard), "--format", args.format]
        if args.as_of is not None:
            argv += ["--as-of", args.as_of]
        scorecard_main(argv)
        return
    try:
        data = load(args.fixture) if args.fixture else None
        result = report(data)
    except (ValueError, RecursionError, OverflowError):
        parser.exit(2, "Campo advisory: invalid_fixture\n")
    except OSError:
        parser.exit(1, "Campo advisory: fixture_unavailable\n")
    print(
        json.dumps(result, indent=2, sort_keys=True)
        if args.format == "json"
        else render_human(result)
    )
