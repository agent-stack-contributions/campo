"""Manage private account-wide allowance readings beside staged routing settings."""

import argparse
import fcntl
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from control_plane.common import yaml_io

Row = dict[str, Any]
FILE = "allowances.json"
WINDOWS = {"short", "weekly"}


def number(value: Any, maximum: int, name: str) -> float:
    if type(value) not in (int, float) or not 0 <= value <= maximum:
        raise ValueError(f"{name} must be between 0 and {maximum}")
    return float(value)


def settings(value: object, groups: set[str]) -> Row:
    raw = yaml_io.mapping(
        value,
        {"windows", "margin", "review_reserve_percent", "unlimited_groups"},
        "routing.allowance",
    )
    windows = yaml_io.mapping(raw.get("windows"), WINDOWS, "allowance.windows")
    if not windows:
        raise ValueError("allowance needs at least one window")
    for key, spec in windows.items():
        fields = {"length_minutes", "max_age_minutes"}
        yaml_io.mapping(spec, fields, key)
        for field in fields:
            # One year admits long plans but catches seconds entered as minutes
            # for long windows. If raised, retest age and reset boundaries.
            yaml_io.integer(spec.get(field), 1, 525600, f"{key}.{field}")
    unlimited = raw.get("unlimited_groups", [])
    if not isinstance(unlimited, list) or not all(
        isinstance(g, str) and g in groups for g in unlimited
    ):
        raise ValueError("unlimited_groups must list known quota groups")
    return {
        "windows": windows,
        "unlimited_groups": unlimited,
        # A quarter gap discounts noise in manual estimates. Smaller gaps can
        # flip close assignments; retest peers just inside and outside the margin.
        "margin": number(raw.get("margin", 0.25), 1, "margin"),
        # Leave roughly the last sixth for reviews. More sends other work away
        # sooner; retest low balances and the reviewer pool exemption.
        "review_reserve_percent": number(
            raw.get("review_reserve_percent", 15), 100, "review_reserve_percent"
        ),
    }


def timestamp(text: str) -> datetime:
    result = datetime.fromisoformat(text)
    if result.tzinfo is None:
        raise ValueError("include the time zone")
    return result.astimezone(UTC)


class SettingsMismatch(ValueError):
    """A saved reading may belong to a previous routing configuration."""


def validate(row: Row, routing: Row, now: datetime) -> None:
    keys = {"group", "window", "remaining", "resets_at", "observed_at", "source"}
    yaml_io.mapping(row, keys, "reading")
    if row.keys() != keys or row["source"] != "manual":
        raise ValueError("expected a manual account reading")
    if (
        row["group"] not in routing["groups"].values()
        or row["window"] not in routing["allowance"]["windows"]
    ):
        raise SettingsMismatch("unknown group or window")
    number(row["remaining"], 100, "remaining")
    observed = timestamp(row["observed_at"])
    reset = timestamp(row["resets_at"])
    length = routing["allowance"]["windows"][row["window"]]["length_minutes"]
    if observed > now or reset <= observed:
        raise ValueError("future observation or reset before observation")
    if reset - observed > timedelta(minutes=length):
        raise SettingsMismatch("reset outside window")


def load(path: Path, routing: Row, now: datetime) -> dict[tuple[str, str], Row]:
    rows = json.loads(path.read_text())
    if not isinstance(rows, list):
        raise ValueError("expected a list of readings")
    result: dict[tuple[str, str], Row] = {}
    for row in rows:
        try:
            validate(row, routing, now)
        except SettingsMismatch:
            continue
        key = row["group"], row["window"]
        if key not in result or timestamp(row["observed_at"]) > timestamp(
            result[key]["observed_at"]
        ):
            result[key] = row
    return result


def update(
    path: Path,
    key: tuple[str, str],
    row: Row | None,
    routing: Row,
    now: datetime | None,
) -> None:
    if (
        key[0] not in routing["groups"].values()
        or key[1] not in routing["allowance"]["windows"]
    ):
        raise ValueError("unknown group or window")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A concurrent writer can publish a later observation while we wait.
        now = now or datetime.now(UTC)
        try:
            data = load(path, routing, now)
        except FileNotFoundError:
            data = {}
        if row is None:
            data.pop(key, None)
        else:
            validate(row, routing, now)
            if timestamp(row["resets_at"]) <= now:
                raise ValueError("reset must be in the future")
            if key in data and timestamp(data[key]["observed_at"]) >= timestamp(
                row["observed_at"]
            ):
                raise ValueError("reading is not newer")
            data[key] = row
        yaml_io.atomic_write_json(path, list(data.values()), mode=0o600)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Account-wide windows only. Do not enter model caps."
    )
    parser.add_argument("--routing", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    put = commands.add_parser("set")
    for cmd in (put, commands.add_parser("clear")):
        cmd.add_argument("group")
        cmd.add_argument("window", choices=sorted(WINDOWS))
    put.add_argument("remaining", type=float)
    put.add_argument("resets_at")
    put.add_argument("--observed-at")
    args = parser.parse_args()
    try:
        routing = json.loads(args.routing.read_text())
        if args.action == "list":
            for model, group in sorted(routing["groups"].items()):
                print(group, model)
            return
        if not routing.get("allowance"):
            parser.error("enable routing.allowance first")
        now = datetime.now(UTC)
        row = None
        if args.action == "set":
            row = {
                "group": args.group,
                "window": args.window,
                "remaining": args.remaining,
                "resets_at": args.resets_at,
                "observed_at": args.observed_at or now.isoformat(),
                "source": "manual",
            }
        update(
            args.routing.with_name(FILE), (args.group, args.window), row, routing, None
        )
    except (ValueError, TypeError, OSError, OverflowError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
