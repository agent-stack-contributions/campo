"""Delivery timer passes do nothing while an update holds new runs."""

import sys
from typing import Any


def exit_if_held(paperclip: Any) -> None:
    """Exit before any task, pause or merge if held, or if Paperclip is silent."""
    try:
        draining = bool(paperclip("/api/instance/task-drain")["draining"])
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"Skipping this pass: could not read the hold ({error}).", flush=True)
        sys.exit(0)
    if draining:
        print("Skipping this pass: new runs are held for an update.", flush=True)
        sys.exit(0)
