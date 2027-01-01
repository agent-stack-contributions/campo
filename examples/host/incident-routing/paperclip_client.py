"""Paperclip Pipelines API client and offline dry-run simulator.

Models the subset of Paperclip's pinned `pipelines.ts` REST contract used by
`controller.py`:

- `POST /api/pipelines/{pipelineId}/cases` rejects `requestKey` when
  `parentCaseId` is absent (`422`), and repeating an existing root `caseKey`
  returns `created: false` without updating fields or changing the stage.
- `PATCH /api/cases/{caseId}` and `POST /api/cases/{caseId}/transition` check
  `expectedVersion` and `leaseToken` before mutating state.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Protocol

# One hour gives a responder time to investigate without losing the lease mid-turn;
# shorter values risk competing claims during slow runs, while longer values leave
# a crashed worker holding the case longer unless a supervisor force-releases it.
DEFAULT_LEASE_SECONDS = 3600
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

DEFAULT_TRANSITIONS: tuple[tuple[str, str], ...] = (
    ("investigating", "escalated"),
    ("investigating", "verifying_recovery"),
    ("escalated", "verifying_recovery"),
    ("verifying_recovery", "resolved"),
    ("verifying_recovery", "investigating"),
    ("verifying_recovery", "escalated"),
    ("resolved", "investigating"),
)


class PaperclipError(RuntimeError):
    """Error carrying an HTTP-like status code from Paperclip."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def as_dict(value: Any) -> dict[str, Any]:
    """Return `value` if it is a dict, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    """Return a shallow copy of `value` if it is a list, otherwise empty."""
    return list(value) if isinstance(value, list) else []


class PaperclipIncidentApi(Protocol):
    """Subset of Paperclip's native Pipelines API used by this adapter."""

    def ingest_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Call `POST /api/pipelines/{pipelineId}/cases`."""

    def patch_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Call `PATCH /api/cases/{caseId}`."""

    def claim_case(
        self, case_id: str, owner: str, lease_seconds: int = DEFAULT_LEASE_SECONDS
    ) -> dict[str, Any]:
        """Call `POST /api/cases/{caseId}/claim`."""

    def release_case(
        self, case_id: str, lease_token: str | None = None, force: bool = False
    ) -> dict[str, Any]:
        """Call `POST /api/cases/{caseId}/release`."""

    def transition_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Call `POST /api/cases/{caseId}/transition`."""

    def rerun_stage_automation(self, case_id: str) -> dict[str, Any]:
        """Call `POST /api/cases/{caseId}/automation/current-stage/rerun`."""

    def link_issue(self, case_id: str, issue_id: str, role: str) -> dict[str, Any]:
        """Call `POST /api/cases/{caseId}/issue-links`."""


class DryRunPaperclipStore:
    """In-memory simulator matching Paperclip's pinned `pipelines.ts` rules."""

    def __init__(
        self,
        *,
        initial_stage: str = "investigating",
        transitions: tuple[tuple[str, str], ...] = DEFAULT_TRANSITIONS,
    ) -> None:
        self.initial_stage = initial_stage
        self.transitions = set(transitions)
        self.cases: dict[str, dict[str, Any]] = {}
        self.by_key: dict[str, str] = {}
        self.wakes: list[dict[str, str]] = []
        self.issue_links: list[dict[str, str]] = []

    def _record_wake(self, case: dict[str, Any], reason: str) -> None:
        self.wakes.append(
            {
                "case_id": str(case["id"]),
                "case_key": str(case["caseKey"]),
                "stage_key": str(case["stageKey"]),
                "reason": reason,
            }
        )

    def _require_case(self, case_id: str) -> dict[str, Any]:
        if case_id not in self.cases:
            raise PaperclipError(404, f"Case not found: {case_id}")
        return self.cases[case_id]

    def _check_version_and_lease(
        self, case: dict[str, Any], payload: dict[str, Any]
    ) -> None:
        expected = payload.get("expectedVersion")
        if expected is not None and int(expected) != int(case["version"]):
            raise PaperclipError(
                409,
                f"Version mismatch for {case['caseKey']}: "
                f"expected {expected}, got {case['version']}",
            )
        current_lease = case.get("leaseToken")
        supplied_lease = payload.get("leaseToken")
        if current_lease is not None and supplied_lease != current_lease:
            raise PaperclipError(409, f"Lease token mismatch for {case['caseKey']}")

    def ingest_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Insert a new case or return the existing root case untouched."""
        if payload.get("requestKey") and not payload.get("parentCaseId"):
            raise PaperclipError(422, "requestKey requires parentCaseId")
        case_key = str(payload["caseKey"])
        if case_key in self.by_key:
            existing = self.cases[self.by_key[case_key]]
            return {"case": copy.deepcopy(existing), "created": False}
        case_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"campo-dry-run:{case_key}"))
        stage_key = str(payload.get("stageKey") or self.initial_stage)
        case = {
            "id": case_id,
            "caseKey": case_key,
            "title": str(payload["title"]),
            "summary": payload.get("summary"),
            "stageKey": stage_key,
            "fields": copy.deepcopy(as_dict(payload.get("fields"))),
            "version": 1,
            "leaseToken": None,
            "leaseOwner": None,
        }
        self.cases[case_id] = case
        self.by_key[case_key] = case_id
        self._record_wake(case, "stage_entry")
        return {"case": copy.deepcopy(case), "created": True}

    def patch_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Update case fields/summary with optimistic concurrency checks."""
        case = self._require_case(case_id)
        self._check_version_and_lease(case, payload)
        if "title" in payload:
            case["title"] = str(payload["title"])
        if "summary" in payload:
            case["summary"] = payload["summary"]
        if "fields" in payload:
            case["fields"] = copy.deepcopy(as_dict(payload["fields"]))
        case["version"] = int(case["version"]) + 1
        return copy.deepcopy(case)

    def claim_case(
        self, case_id: str, owner: str, lease_seconds: int = DEFAULT_LEASE_SECONDS
    ) -> dict[str, Any]:
        """Grant a single-owner lease unless another responder holds it."""
        _ = lease_seconds
        case = self._require_case(case_id)
        if case.get("leaseToken") is not None:
            raise PaperclipError(
                409, f"Case {case['caseKey']} is already leased by {case['leaseOwner']}"
            )
        token = str(uuid.uuid4())
        case["leaseToken"] = token
        case["leaseOwner"] = owner
        return {"case": copy.deepcopy(case), "leaseToken": token}

    def release_case(
        self, case_id: str, lease_token: str | None = None, force: bool = False
    ) -> dict[str, Any]:
        """Release a lease held by the caller, or force-release on worker outage."""
        case = self._require_case(case_id)
        current = case.get("leaseToken")
        if current is None:
            return copy.deepcopy(case)
        if not force and lease_token != current:
            raise PaperclipError(409, f"Lease token mismatch for {case['caseKey']}")
        case["leaseToken"] = None
        case["leaseOwner"] = None
        return copy.deepcopy(case)

    def transition_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Move a case along an allowed transition and fire stage automation."""
        case = self._require_case(case_id)
        self._check_version_and_lease(case, payload)
        target = str(payload["toStageKey"])
        source = str(case["stageKey"])
        if not payload.get("force") and (source, target) not in self.transitions:
            raise PaperclipError(422, f"Transition not allowed: {source} -> {target}")
        case["stageKey"] = target
        case["version"] = int(case["version"]) + 1
        if target in {"investigating", "escalated"}:
            self._record_wake(case, f"stage_entry:{source}->{target}")
        return copy.deepcopy(case)

    def rerun_stage_automation(self, case_id: str) -> dict[str, Any]:
        """Re-run the current stage's routine automation for an urgent update."""
        self._require_case(case_id)
        self._record_wake(self.cases[case_id], "current_stage_rerun")
        return {"status": "queued", "caseId": case_id}

    def link_issue(self, case_id: str, issue_id: str, role: str) -> dict[str, Any]:
        """Attach an engineering fix issue without duplicating existing links."""
        self._require_case(case_id)
        link = {"caseId": case_id, "issueId": issue_id, "role": role}
        if link not in self.issue_links:
            self.issue_links.append(link)
        return copy.deepcopy(link)


def _validate_paperclip_url(base_url: str) -> str:
    """Require HTTPS for remote hosts and allow plain HTTP only on loopback."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise ValueError(
            "Paperclip base_url must be an absolute https:// or loopback http:// URL"
        )
    if parsed.username or parsed.password:
        raise ValueError("Paperclip base_url must not include embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Paperclip base_url must not include query or fragment parts")
    host = parsed.hostname.lower()
    is_loopback = host in _LOOPBACK_HOSTS
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if parsed.scheme == "http" and not is_loopback:
        raise ValueError("Paperclip base_url must use https:// for non-loopback hosts")
    return cleaned


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse 3xx redirects so bearer tokens never leak or downgrade to HTTP."""

    def redirect_request(  # noqa: PLR0913  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        _ = (req, fp, msg, headers, newurl)
        raise PaperclipError(
            int(code), "Redirects are refused to prevent token leakage or downgrade"
        )


class HttpPaperclipClient:
    """Minimal stdlib HTTP client for Paperclip's live Pipelines REST API.

    Note: this client sends bearer tokens and models the pinned `pipelines.ts`
    REST routes, but live write endpoints have not yet been verified against a
    running Paperclip instance.
    """

    def __init__(
        self, base_url: str, pipeline_id: str, token: str, timeout: float = 20.0
    ) -> None:
        self.base_url = _validate_paperclip_url(base_url)
        self.pipeline_id = pipeline_id
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirectHandler)

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        # _validate_paperclip_url restricts schemes to https:// or loopback http://,
        # and _NoRedirectHandler refuses redirects.
        req = urllib.request.Request(  # noqa: S310
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode()
                parsed = json.loads(raw) if raw else {}
                return parsed if isinstance(parsed, dict) else {"data": parsed}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise PaperclipError(exc.code, detail) from exc

    def ingest_case(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/pipelines/{self.pipeline_id}/cases", payload
        )

    def patch_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/cases/{case_id}", payload)

    def claim_case(
        self, case_id: str, owner: str, lease_seconds: int = DEFAULT_LEASE_SECONDS
    ) -> dict[str, Any]:
        """Claim a case lease for the authenticated bearer principal.

        Paperclip's `claimCaseSchema` accepts only `leaseSeconds` and binds lease
        ownership to the caller's auth principal rather than a request field.
        Real multi-responder handoff therefore needs one client/token per
        responder; a single service token tracks only the logical responder name
        in `fields`. See `DEFAULT_LEASE_SECONDS` for the 3600 s trade-off.
        """
        _ = owner
        return self._request(
            "POST", f"/api/cases/{case_id}/claim", {"leaseSeconds": lease_seconds}
        )

    def release_case(
        self, case_id: str, lease_token: str | None = None, force: bool = False
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"force": force}
        if lease_token is not None:
            body["leaseToken"] = lease_token
        return self._request("POST", f"/api/cases/{case_id}/release", body)

    def transition_case(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/api/cases/{case_id}/transition", payload)

    def rerun_stage_automation(self, case_id: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/cases/{case_id}/automation/current-stage/rerun", {}
        )

    def link_issue(self, case_id: str, issue_id: str, role: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/cases/{case_id}/issue-links",
            {"issueId": issue_id, "role": role},
        )
