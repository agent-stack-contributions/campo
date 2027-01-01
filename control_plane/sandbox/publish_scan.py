"""Check the final public text with host data and the pinned secret rules."""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from control_plane.sandbox.handoff import git
from control_plane.sandbox.publish_evidence import Hold
from skills.field_feedback import field_feedback as field
from skills.field_feedback import scanner


class Denylist(Protocol):
    """The feedback service supplies its host-only TenantDenylist."""

    @property
    def names(self) -> tuple[str, ...]: ...
    @property
    def hostnames(self) -> tuple[str, ...]: ...
    @property
    def addresses(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class Text:
    location: str
    value: str
    first: int = 1
    added: bool = True


INTERNAL = re.compile(
    r"CAM-\d+|\bpc-[\w-]+|\b(?:forgejo|paperclip|hermes)(?=[:./]|\b.*\.home\.arpa)|\.home\.arpa\b|/opt/knowledge\b|\bCAMPO_VAULT\b|/vault/",
    re.I,
)
KEY = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----", re.I)


def changed_text(
    repo: Path, base: str, commit: str, path: str, limit: int
) -> list[Text]:
    # Inspect blobs, not just Git's binary marker: attributes can force text diffs.
    versions: list[list[str]] = []
    for revision in (base, commit):
        entry = git(
            repo, "--literal-pathspecs", "ls-tree", "-z", revision, "--", path, raw=True
        )
        if not entry:
            versions.append([])
            continue
        blob = entry.split("\t", 1)[0].split()[2]
        if int(git(repo, "cat-file", "-s", blob)) > limit:
            raise Hold("Oversized changed file.")
        content = git(repo, "cat-file", "blob", blob, raw=True)
        if any(ord(c) < 32 and c not in "\t\r\n" for c in content):
            raise Hold("Binary changed file.")
        content.encode("utf-8")
        versions.append(re.findall(r"[^\n]*\n|[^\n]+$", content))
    patch = git(
        repo,
        "--literal-pathspecs",
        "diff",
        "--text",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "-U0",
        base,
        commit,
        "--",
        path,
        raw=True,
    )
    # Git supplies the old and new line offsets. Split only on LF to preserve CR.
    texts = [Text("file name", path)]
    for match in re.finditer(r"(?m)^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", patch):
        for index, (line, count) in enumerate(
            ((match[1], match[2]), (match[3], match[4]))
        ):
            start = int(line) - 1
            length = int(count or "1")
            if length:
                content = "".join(versions[index][start : start + length])
                texts.append(Text(path, content, start + 1, bool(index)))
    if len(texts) == 1 and versions[0] != versions[1]:
        raise Hold("Cannot locate changed lines.")
    return texts


def check_site(repo: Path, base: str, company: field.CompanyData, text: Text) -> None:
    for number, line in enumerate(text.value.split("\n"), text.first):
        where = f"{text.location}:{number}"
        if any(
            value.casefold() in line.casefold()
            for value in (*company.names, *company.hostnames, *company.addresses)
        ):
            raise Hold("Site data at " + where)
        if KEY.search(line):
            raise Hold("Private key at " + where)
        if text.added and INTERNAL.search(line):
            raise Hold("Internal reference at " + where)
        for match in scanner._EMAIL_RE.finditer(line):
            # Git narrows the pinned tree to lines that may contain the address.
            lines = git(
                repo,
                "grep",
                "-I",
                "-h",
                "-F",
                "-e",
                match[0],
                base,
                "--",
                raw=True,
                accept=(0, 1),
            )
            if not any(
                upstream[0] == match[0]
                for upstream in scanner._EMAIL_RE.finditer(lines)
            ):
                raise Hold("New email address at " + where)


def secrets(repo: Path, base: str, texts: list[Text]) -> None:
    # The field report helper uses default rules; publication needs the base allowlist.
    with TemporaryDirectory() as temp:
        root = Path(temp)
        config = root / "rules.toml"
        config.write_text(git(repo, "show", f"{base}:.gitleaks.toml", raw=True))
        directory = root / "input"
        directory.mkdir()
        for i, text in enumerate(texts):
            (directory / str(i)).write_text(text.value)
        try:
            result = subprocess.run(  # noqa: S603 -- fixed scanner arguments, no shell
                [  # noqa: S607 -- host PATH
                    "gitleaks",
                    "dir",
                    "--no-banner",
                    "--redact",
                    "--ignore-gitleaks-allow",
                    "--config",
                    str(config),
                    "--report-format",
                    "json",
                    "--report-path",
                    "report.json",
                    "--exit-code",
                    "10",
                    "input",
                ],
                cwd=root,
                env={"PATH": os.environ.get("PATH", os.defpath)},
                capture_output=True,
                check=False,
                timeout=scanner._GITLEAKS_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Hold("Gitleaks unavailable or timed out.") from error
        if result.returncode not in (0, 10):
            raise Hold("Gitleaks failed.")
        report = json.loads((root / "report.json").read_text())
        if not isinstance(report, list) or (result.returncode and not report):
            raise Hold("Incomplete Gitleaks report.")
        if report:
            first = report[0]
            text = texts[int(Path(first["File"]).name)]
            line = text.first + int(first["StartLine"]) - 1
            raise Hold(f"Secret at {text.location}:{line}")


def scan(repo: Path, base: str, deny: Denylist, texts: list[Text]) -> None:
    company = field.CompanyData(deny.names, deny.hostnames, deny.addresses)
    values = (*company.names, *company.hostnames, *company.addresses)
    if not values or not all(value.strip() for value in values):
        raise Hold("Missing or empty host denylist.")
    for text in texts:
        check_site(repo, base, company, text)
    secrets(repo, base, texts)
