"""Scan field-feedback drafts for private deployment data and secrets."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from skills.field_feedback.models import (
    CompanyData,
    FieldFeedbackError,
    ScanFinding,
    ScanResult,
)

_HOSTNAME_RE = re.compile(
    r"(?<![A-Za-z0-9_@/\\])"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\b"
)
_URL_RE = re.compile(r"(?i)(?<![A-Za-z0-9+.-])[a-z][a-z0-9+.-]*://[^\s<>\"']+")
_PATH_RE = re.compile(r"(?<![\w:./\\])(?:/[A-Za-z0-9._-]+){2,}")
# Log labels, volume options, and scp-style hosts often put a colon directly
# before an absolute path. Keep this separate from _PATH_RE so the second slash
# in an https:// URL cannot start a path match. Test an allowed URL before
# changing these lookbehinds.
_COLON_PATH_RE = re.compile(r"(?<=:)(?:/[A-Za-z0-9._-]+){2,}")
_RELATIVE_PATH_RE = re.compile(r"(?<![\w:./\\])(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+")
_WINDOWS_PATH_RE = re.compile(r"(?i)(?<![\w\\])[a-z]:[\\/](?:[^\\\s/]+[\\/]?)+")
_UNC_PATH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9._-]+"
    r"(?:\\[A-Za-z0-9._-]+)*"
)
_NETWORK_SHARE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_:/\\])//[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"
    r"(?:/[A-Za-z0-9._-]+)*"
)
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(
    # A colon can be a log-label delimiter (for example, ``peer:fe80::1``).
    # Do not start inside a word: Foo::bar must not become the valid IPv6 ::ba.
    # Allow that delimiter even when the label ends in a hex letter (``node:``).
    r"(?<![A-Za-z0-9_.])"
    r"(?:[0-9A-Fa-f]{0,4}:){2,}"
    r"[0-9A-Fa-f:.]*(?![0-9A-Fa-f:.])"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@"
    r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_-])"
)
_TICKET_PATTERNS = (
    re.compile(r"\b[A-Z][A-Z0-9_]+-\d+\b"),
    re.compile(
        r"(?i)\b(?:ticket|issue|jira|zendesk|servicenow|support)\s*"
        r"(?:#|no\.?|number|id)?\s*\d+\b"
    ),
    re.compile(
        r"(?i)\b(?:pasted\s+ticket(?!\s+text)|support\s+ticket|"
        r"jira\s+ticket|zendesk\s+ticket)\b"
    ),
)
_SECRET_PATTERNS = (
    ("secret", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    # The {8,} minimum is the shortest useful credential assignment here. Shorter
    # values are too easy to confuse with ordinary prose; test planted short and
    # long values before changing this threshold.
    (
        "secret",
        re.compile(
            # The boundary must allow prefixes such as DB_PASSWORD and
            # AWS_SECRET_ACCESS_KEY. Optional quotes also cover JSON assignments.
            r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|secret|password|passwd|token|credential|"
            r"access[_-]?key)\s*['\"]?\s*[:=]\s*['\"]?[^\s'\"]{8,}"
        ),
    ),
    ("secret", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    # The {20,} minimum avoids treating short GitHub-like words as tokens. Test
    # both sides of this boundary with synthetic tokens before changing it.
    (
        "secret",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
)
_NON_TICKET_IDENTIFIERS = re.compile(r"(?i)(?:utf|ascii|iso|ansi)(?:-|\s)?\d+(?:-\d+)*")
_ORDINARY_SLASH_PHRASES = {"and/or", "or/and", "yes/no", "no/yes"}
# The 15 s Git bound stops a broken local repository from hanging filing. A
# timeout is a scan error; test a slow Git operation before changing this limit.
_GIT_TIMEOUT_SECONDS = 15


# The 30 s gitleaks bound allows large reports but must never hang the operator.
# A timeout fails closed; test a large synthetic report before changing this limit.
_GITLEAKS_TIMEOUT_SECONDS = 30


_PUBLIC_HOSTNAMES = {
    "api.github.com",
    "docs.github.com",
    "example.com",
    "example.net",
    "example.org",
    "github.com",
    "gitlab.com",
    "localhost",
    "pypi.org",
    "python.org",
    "www.github.com",
}
# These are public documentation or API endpoints, not private deployment hosts.
# Keep this allowlist small; test an internal hostname and a public URL before
# adding or removing an entry.


def _line_number(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def dedupe_findings(findings: Sequence[ScanFinding]) -> tuple[ScanFinding, ...]:
    return tuple(dict.fromkeys(findings))


def load_company_data(path: Path) -> CompanyData:
    """Load a private JSON list without including its values in errors."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise FieldFeedbackError(
            "could not read the private company-data list"
        ) from error
    allowed = {"names", "hostnames", "addresses", "ticket_patterns"}
    if not isinstance(raw, dict) or any(key not in allowed for key in raw):
        raise FieldFeedbackError("the private company-data list has an invalid schema")
    lists: dict[str, tuple[str, ...]] = {}
    for key in allowed:
        value = raw.get(key, [])
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            raise FieldFeedbackError(
                "the private company-data list has an invalid entry"
            )
        lists[key] = tuple(item.strip() for item in value)
    try:
        for pattern in lists["ticket_patterns"]:
            re.compile(pattern, re.IGNORECASE)
    except re.error as error:
        raise FieldFeedbackError("the private ticket pattern is invalid") from error
    return CompanyData(
        names=lists["names"],
        hostnames=lists["hostnames"],
        addresses=lists["addresses"],
        ticket_patterns=lists["ticket_patterns"],
    )


def _literal_findings(
    text: str, category: str, values: Sequence[str]
) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for value in values:
        if not value:
            continue
        for match in re.finditer(re.escape(value), text, re.IGNORECASE):
            findings.append(ScanFinding(category, _line_number(text, match.start())))
    return findings


def _hostname_is_sensitive(value: str) -> bool:
    """Reject numeric versions and one-letter abbreviations such as ``e.g.``."""
    labels = value.rstrip(".").split(".")
    return (
        len(labels) >= 2
        and len(labels[-1]) >= 2
        and labels[-1].isalpha()
        and any(any(char.isalpha() for char in label) for label in labels[:-1])
    )


def _relative_path_is_sensitive(value: str) -> bool:
    """Avoid treating ordinary slash-separated prose as a file path."""
    if value.casefold() in _ORDINARY_SLASH_PHRASES:
        return False
    segments = value.split("/")
    return len(segments) >= 3 or any("." in segment for segment in segments)


def _hostname_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for match in _HOSTNAME_RE.finditer(text):
        value = match.group(0)
        normalized = value.rstrip(".").casefold()
        if normalized in _PUBLIC_HOSTNAMES or not _hostname_is_sensitive(value):
            continue
        findings.append(ScanFinding("hostname", _line_number(text, match.start())))
    return findings


def _url_host_findings(text: str) -> list[ScanFinding]:
    """Check every URL host, including single-label and non-HTTP hosts."""
    findings: list[ScanFinding] = []
    for match in _URL_RE.finditer(text):
        # Sentence punctuation is not part of the host. Keep IPv6's closing
        # bracket intact so urlsplit can parse the literal correctly.
        candidate = match.group(0).rstrip(".,;!?")
        while candidate.endswith((")", "}")):
            candidate = candidate[:-1]
        if candidate.endswith("]") and "[" not in candidate:
            candidate = candidate[:-1]
        try:
            parsed = urlsplit(candidate)
            hostname = parsed.hostname
            # Accessing port validates it as well as the host. An invalid URL
            # must not become an unchecked path around the redaction scan.
            _ = parsed.port
        except ValueError:
            findings.append(ScanFinding("hostname", _line_number(text, match.start())))
            continue
        if parsed.username is not None or parsed.password is not None:
            findings.append(ScanFinding("secret", _line_number(text, match.start())))
        normalized = hostname.rstrip(".").casefold() if hostname else ""
        if normalized not in _PUBLIC_HOSTNAMES:
            findings.append(ScanFinding("hostname", _line_number(text, match.start())))
    return findings


def _path_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for pattern in (_PATH_RE, _COLON_PATH_RE, _RELATIVE_PATH_RE, _WINDOWS_PATH_RE):
        for match in pattern.finditer(text):
            value = match.group(0)
            if pattern is _RELATIVE_PATH_RE and not _relative_path_is_sensitive(value):
                continue
            findings.append(ScanFinding("file_path", _line_number(text, match.start())))
    return findings


def _network_share_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for pattern in (_UNC_PATH_RE, _NETWORK_SHARE_RE):
        for match in pattern.finditer(text):
            findings.append(
                ScanFinding("network_share", _line_number(text, match.start()))
            )
    return findings


def _address_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for pattern in (_IP_RE, _IPV6_RE):
        for match in pattern.finditer(text):
            # The matcher can include sentence punctuation or one log colon.
            # Try the address as written first: an address ending in :: is valid
            # and must not lose its own delimiter. Only then remove one trailing
            # colon (and a sentence dot) before validation.
            value = match.group(0)
            candidates = [value]
            if value.endswith("."):
                value = value[:-1]
                candidates.append(value)
            if value.endswith(":"):
                candidates.append(value[:-1])
            # A label made only of hex digits can be consumed as the first
            # IPv6 group. If the complete match is not an address, retry after
            # removing that first group (for example, db:2001:db8:1:2:3:4:5:6).
            for candidate in tuple(candidates):
                if ":" in candidate:
                    candidates.append(candidate.split(":", 1)[1])
            for candidate in candidates:
                try:
                    ipaddress.ip_address(candidate)
                except ValueError:
                    continue
                findings.append(
                    ScanFinding("address", _line_number(text, match.start()))
                )
                break
    return findings


def _email_findings(text: str) -> list[ScanFinding]:
    return [
        ScanFinding("email_address", _line_number(text, match.start()))
        for match in _EMAIL_RE.finditer(text)
    ]


def _secret_and_ticket_findings(text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    for category, pattern in _SECRET_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(ScanFinding(category, _line_number(text, match.start())))
    for pattern in _TICKET_PATTERNS:
        for match in pattern.finditer(text):
            value = match.group(0)
            if _NON_TICKET_IDENTIFIERS.fullmatch(value):
                continue
            findings.append(
                ScanFinding("ticket_text", _line_number(text, match.start()))
            )
    return findings


def scan_company_data(text: str, company: CompanyData) -> ScanResult:
    """Find deployment data without publishing any matched private value."""
    findings = [
        *_literal_findings(text, "customer_name", company.names),
        *_literal_findings(text, "hostname", company.hostnames),
        *_literal_findings(text, "address", company.addresses),
        *_hostname_findings(text),
        *_url_host_findings(text),
        *_path_findings(text),
        *_network_share_findings(text),
        *_address_findings(text),
        *_email_findings(text),
        *_secret_and_ticket_findings(text),
    ]
    for private_pattern in company.ticket_patterns:
        try:
            compiled = re.compile(private_pattern, re.IGNORECASE)
        except re.error:
            return ScanResult(error="invalid private ticket pattern")
        for match in compiled.finditer(text):
            findings.append(
                ScanFinding("ticket_text", _line_number(text, match.start()))
            )
    return ScanResult(dedupe_findings(findings))


def _scanner_environment() -> dict[str, str]:
    """Do not inherit repository or scanner configuration for a temporary scan."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_", "GITLEAKS_"))
    }


def _run_git(arguments: Sequence[str], cwd: Path) -> None:
    subprocess.run(  # noqa: S603 -- fixed local Git argument vector
        ["git", *arguments],  # noqa: S607 -- use the operator PATH
        cwd=cwd,
        env=_scanner_environment(),
        check=True,
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
    )


def run_gitleaks(text: str, executable: str = "gitleaks") -> ScanResult:
    """Scan a temporary staged report with the maintained gitleaks scanner.

    Scanner output is deliberately discarded: it can contain the planted value.
    Missing tools, Git errors, timeouts, and abnormal exits are scan errors.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="campo-field-feedback-") as directory:
            root = Path(directory)
            (root / "report.md").write_text(text, encoding="utf-8")
            _run_git(["init", "--quiet", str(root)], root)
            _run_git(["-C", str(root), "add", "report.md"], root)
            completed = subprocess.run(  # noqa: S603 -- fixed scanner arguments
                [
                    executable,
                    "protect",
                    "--staged",
                    "--redact",
                    "--no-banner",
                    "--exit-code",
                    "1",
                    # Inline allow comments in a report must not disable scanning.
                    "--ignore-gitleaks-allow",
                ],
                cwd=root,
                env=_scanner_environment(),
                capture_output=True,
                text=True,
                timeout=_GITLEAKS_TIMEOUT_SECONDS,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        return ScanResult(error="secret scanner could not run")
    if completed.returncode == 0:
        return ScanResult()
    if completed.returncode == 1:
        return ScanResult((ScanFinding("secret"),))
    return ScanResult(error=f"secret scanner exited with status {completed.returncode}")
