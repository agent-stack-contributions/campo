"""Exercise real compaction, store and archive reader; no network or model calls."""

import importlib
import json
import os
import runpy
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch


def cycle(home: Path, number: int) -> None:
    session = importlib.import_module("hermes_state").SessionDB(home / "state.db")
    compressor = importlib.import_module("agent.context_compressor").ContextCompressor(
        "test", config_context_length=32000, quiet_mode=True
    )
    new = importlib.import_module("persistence.conversation.messages").NewMessage
    if not number:
        session.create_session("long", "cli")
        session.append_message("long", "user", str(home / "cache/spillover/read.txt"))
    else:
        assert session.get_messages_as_conversation("long")
    for i in range(32):
        key = f"call_{number}_{i}"
        session.append_message("long", "user", f"collect {key}")
        session.append_message(
            "long",
            "assistant",
            "",
            tool_calls=[
                {
                    "id": key,
                    "type": "function",
                    "function": {"name": "terminal", "arguments": "{}"},
                }
            ],
        )
        session.append_message(
            "long",
            "tool",
            key + " result" * 1800,
            tool_call_id=key,
            tool_name="terminal",
        )
        session.append_message("long", "assistant", "done")
    rows = session.get_messages_as_conversation("long")
    with patch.object(
        compressor,
        "_call_summary_llm",
        return_value="Collected command results for the user. " * 30,
    ):
        compacted = compressor.compress(rows, force=True)
    assert 0 < len(compacted) < len(rows)
    session._store.messages.compact(
        "long",
        [
            new(
                role=r["role"],
                content=r.get("content"),
                tool_calls=tuple(r.get("tool_calls") or ()),
                tool_call_id=r.get("tool_call_id"),
                compressed_summary=bool(r.get("_compressed_summary")),
            )
            for r in compacted
        ],
    )
    session.close()


def history(home: Path) -> Any:
    session = importlib.import_module("hermes_state").SessionDB(home / "state.db")
    try:
        return session.export_session(
            "long", include_compacted=True
        ), session.get_messages_as_conversation("long")
    finally:
        session.close()


def main() -> None:
    sys.addaudithook(
        runpy.run_path(str(Path(__file__).with_name("hermes_probe.py")))["deny_network"]
    )
    sys.path.insert(0, sys.argv[1])
    home = Path(os.environ["HERMES_HOME"])
    mint = importlib.import_module("hermes_cli._launchers").mint_launcher
    assert mint(
        "hermes", Path(sys.argv[1]), home.parent / "bin", Path(sys.executable), None
    )
    spill = home / "cache/spillover/read.txt"
    spill.parent.mkdir(parents=True)
    spill.write_bytes(b"keep")
    for number in range(3):
        cycle(home, number)
    refs = importlib.import_module("tools.tool_result_storage").referenced_archive_refs(
        home
    )
    assert type(refs) is set
    assert "cache/spillover/read.txt" in refs
    assert any(ref.startswith("cache/pruned/") for ref in refs), len(refs)
    original = {ref: (home / ref).read_bytes() for ref in refs}
    before = history(home)
    stale = home / "cache/pruned/orphan.txt"
    stale.write_bytes(b"lost commit")
    for path in (home / "cache").glob("*/*"):
        os.utime(path, (1, 1))
    info = home.stat()
    options = {
        "apply": True,
        "identity": [info.st_dev, info.st_ino],
        "min_age_hours": 24,
        "max_deletions": 1000,
        "timeout_seconds": 60,
        "duplicates": True,
    }
    sweep = runpy.run_path(sys.argv[2])["sweep"]
    storage = importlib.import_module("tools.tool_result_storage")
    parse = storage.archive_refs_in_text
    calls = 0

    def interrupted(*values: Any) -> set[str]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("interrupted reference scan")
        return set(parse(*values))

    with patch.object(storage, "archive_refs_in_text", interrupted):
        failed = sweep(home, options)
        assert calls == 2
        assert failed["errors"]
        assert failed["removed"]["files"] == 0
        assert stale.exists()
    report = sweep(home, options)
    assert not report["errors"], report
    assert not stale.exists(), report
    assert all((home / ref).read_bytes() == data for ref, data in original.items())
    assert before == history(home)
    session = importlib.import_module("hermes_state").SessionDB(home / "state.db")
    session.append_message(
        "long",
        "user",
        "see cache/pruned/p1.json. and cache/pruned/p2.json... "
        "_~/.hermes/cache/pruned/p3.json_ and cache/pruned/p4.json- "
        "and cache/pruned/p5.json.Next sentence.",
    )
    session.close()
    for name in ("p1.json", "p2.json", "p3.json", "p4.json", "p5.json", "orphan.txt"):
        target = stale.with_name(name)
        target.write_bytes(b"duplicate")
        os.utime(target, (1, 1))
    print(
        json.dumps(
            {
                "cycles": 3,
                "interrupted_scan_removed": failed["removed"]["files"],
                "verified": len(refs),
                "history_unchanged": True,
                "report": report,
            }
        )
    )


if __name__ == "__main__":
    main()
