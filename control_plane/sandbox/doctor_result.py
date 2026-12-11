"""Describe and render a single sandbox doctor finding."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Result:
    """One named expectation. `subject` is a role, an object or a service part."""

    service: str
    subject: str
    ok: bool
    detail: str = ""
    fix: str = ""
    # True when doctor can't tell. A skipped check is shown, never reported as a PASS,
    # and doesn't fail the run.
    skipped: bool = False

    def __str__(self) -> str:
        label = "SKIP" if self.skipped else "PASS" if self.ok else "FAIL"
        head = f"{label} {self.service} {self.subject}"
        text = f"{head}: {self.detail}" if self.detail else head
        return text if self.ok and not self.skipped else f"{text}\n  fix: {self.fix}"
