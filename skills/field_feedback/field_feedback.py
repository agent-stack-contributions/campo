"""Prepare and optionally file a sanitized field-deployment GitHub issue.

No network request is made until ``send_issue`` receives both an exact operator
confirmation and a clean scan of the exact title and body. Test data is synthetic.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Sequence
from pathlib import Path

from skills.field_feedback.form import (
    heading_labels,
    load_form,
    load_values,
    render_body,
)
from skills.field_feedback.models import (
    CompanyData,
    DeliveryOutcomeUnknown,
    FieldFeedbackError,
    FormError,
    FormField,
    IssueTransport,
    PreparedSubmission,
    ScanError,
    ScanFinding,
    Scanner,
    ScanResult,
)
from skills.field_feedback.scanner import (
    load_company_data,
    run_gitleaks,
    scan_company_data,
)
from skills.field_feedback.transport import (
    DEFAULT_API_URL,
    GitHubIssueTransport,
    prepare_submission,
    send_issue,
    validate_api_url,
)

__all__ = [
    "DEFAULT_API_URL",
    "CompanyData",
    "DeliveryOutcomeUnknown",
    "FieldFeedbackError",
    "FormError",
    "FormField",
    "GitHubIssueTransport",
    "IssueTransport",
    "PreparedSubmission",
    "ScanError",
    "ScanFinding",
    "ScanResult",
    "Scanner",
    "heading_labels",
    "load_company_data",
    "load_form",
    "load_values",
    "main",
    "prepare_submission",
    "render_body",
    "run_cli",
    "run_gitleaks",
    "scan_company_data",
    "send_issue",
]


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--form", type=Path, required=True)
    parser.add_argument("--values", type=Path, required=True)
    parser.add_argument("--company-data", type=Path, required=True)
    parser.add_argument("--repo", default=os.environ.get("CAMPO_FIELD_REPO", ""))
    parser.add_argument("--title", required=True)
    parser.add_argument("--api-url", default=DEFAULT_API_URL)
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="show a clean report without requesting confirmation or sending",
    )
    return parser


def _report_scan_refusal(scan: ScanResult, output: Callable[[str], None]) -> None:
    """Report only safe finding metadata and a generic refusal reason."""
    for finding in scan.findings:
        line = finding.line if finding.line is not None else "unknown"
        output(f"Redaction finding: {finding.category}; line {line}.")
    output("Refused: redaction found sensitive data or the scan could not complete.")


def _confirm_submission(
    repo: str,
    input_func: Callable[[str], str],
    output: Callable[[str], None],
) -> bool:
    """Ask for exact confirmation after the operator has seen the submission."""
    try:
        answer = input_func(
            "Type CONFIRM to send this exact title and body to "
            f"{repo or 'the target repository'}: "
        )
    except (EOFError, KeyboardInterrupt):
        output("Not sent: operator confirmation was not given.")
        return False
    if answer.strip() != "CONFIRM":
        output("Not sent: operator confirmation was not given.")
        return False
    return True


def _display_submission(
    submission: PreparedSubmission,
    repo: str,
    api_url: str,
    output: Callable[[str], None],
) -> None:
    """Print the exact submission and any non-default API URL before confirmation."""
    output(f"Title: {submission.title}")
    output(f"Repository: {repo or 'not set'}")
    if api_url != DEFAULT_API_URL:
        output(f"API URL: {api_url}")
    output(submission.body)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    input_func: Callable[[str], str] = input,
    output: Callable[[str], None] = print,
    transport: IssueTransport | None = None,
    scanner: Scanner | None = None,
) -> int:
    """Run the interactive, fail-closed filing workflow."""
    args = _argument_parser().parse_args(argv)
    try:
        validated_api_url = validate_api_url(args.api_url)
        fields = load_form(args.form)
        values = load_values(args.values, fields)
        body = render_body(fields, values)
        company = load_company_data(args.company_data)
        submission = prepare_submission(
            args.title,
            body,
            fields,
            company,
            scanner=scanner,
        )
    except (FieldFeedbackError, OSError, ValueError):
        output("Refused: the form, values, API URL, or private data list is invalid.")
        return 2
    if not submission.scan.clean:
        _report_scan_refusal(submission.scan, output)
        return 2

    _display_submission(submission, args.repo, validated_api_url, output)
    if args.prepare_only:
        return 0
    if not _confirm_submission(args.repo, input_func, output):
        return 3

    try:
        if transport is None:
            token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
            if not token:
                raise FieldFeedbackError("GitHub token unavailable")
            if not args.repo:
                raise FieldFeedbackError("repository unavailable")
            transport = GitHubIssueTransport(token, validated_api_url)
        result = send_issue(
            submission, repo=args.repo, confirmed=True, transport=transport
        )
    except DeliveryOutcomeUnknown:
        output("Outcome unknown: check the repository before retrying.")
        return 5
    except (FieldFeedbackError, OSError, ValueError, PermissionError):
        output("Not sent: delivery failed or the submission was not confirmed.")
        return 4
    number = result.get("number")
    output(f"Issue created: {number}" if number is not None else "Issue created.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
