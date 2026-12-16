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


SUBCOMMANDS = ("staffing", "trace", "identity", "telemetry", "scorecard", "collect")


class AdvisoryParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Campo advisory: invalid_arguments\n")


def _run_staffing(argv: list[str]) -> None:
    parser = AdvisoryParser(
        prog="campo advisory staffing",
        description="Read-only staffing advisory from a local fixture file.",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument(
        "--fixture", type=Path, help="Read a sanitized synthetic fixture file"
    )
    args = parser.parse_args(argv)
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


def main(argv: list[str]) -> None:
    """Dispatch `campo advisory <subcommand>` cleanly with lazy module imports."""
    head = argv[0] if argv else ""
    if head == "staffing":
        _run_staffing(argv[1:])
        return
    if head == "trace":
        from control_plane.advisory.trace import main as trace_main

        trace_main(argv[1:])
        return
    if head == "identity":
        from control_plane.advisory.identity import main as identity_main

        identity_main(argv[1:])
        return
    if head == "telemetry":
        from control_plane.advisory.telemetry import main as telemetry_main

        telemetry_main(argv[1:])
        return
    if head == "scorecard":
        from control_plane.advisory.scorecard import main as scorecard_main

        scorecard_main(argv[1:])
        return
    if head == "collect":
        from control_plane.advisory.collect import main as collect_main

        collect_main(argv[1:])
        return

    parser = AdvisoryParser(prog="campo advisory", description=__doc__)
    parser.add_argument("subcommand", choices=SUBCOMMANDS)
    parser.parse_args(argv)
