"""Argument parser for campo host commands."""

import argparse
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="campo host",
        description="Deploy and check Campo directly on a connected Linux host.",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("plan", "Validate host YAML and print the deployment plan"),
        ("apply", "Render configs/units and start Paperclip and Hermes"),
        (
            "prune-archives",
            "Preview unreferenced Hermes archives; --apply deletes files",
        ),
        ("prune-dumps", "Preview Hermes dump retention; --apply deletes files"),
        ("doctor", "Check host binaries, Paperclip health, and Hermes gateways"),
    ):
        # Require the full --apply so --app never authorizes deletion.
        cmd = sub.add_parser(
            name, help=help_text, allow_abbrev=not name.startswith("prune-")
        )
        if name == "prune-archives":
            cmd.add_argument("--duplicates", action="store_true")
        if name.startswith("prune-"):
            cmd.add_argument("--apply", action="store_true")
        cmd.add_argument("config", type=Path, help="Path to host YAML configuration")
        if name == "apply":
            cmd.add_argument(
                "--render-only",
                action="store_true",
                help="Write files and systemd units without starting services",
            )
        if name in ("plan", "doctor"):
            cmd.add_argument(
                "--format",
                choices=("text", "json"),
                default="text",
                help="Output format (default: text)",
            )
            cmd.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser
