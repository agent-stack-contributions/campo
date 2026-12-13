"""Read-only HTTP probes shared by host preflight and the unprivileged worker."""

import json
import re
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MIN_VERSION = "1.113.1"
DENIED = {401, 403}
POLICY = {"min_litellm_version", "fail_closed_budget_enforcement"}


class ProbeError(RuntimeError):
    """Only fixed diagnostics and status codes may cross the probe boundary."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def request(
    url: str, key: str | None = None, method: str = "GET", *, read: bool = True
) -> tuple[int, Any]:
    # Never send keys through an environment proxy or follow a redirect.
    if not url.startswith(("http://", "https://")):
        raise ProbeError("Use an HTTP or HTTPS gateway.")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        req = Request(url, headers=headers, method=method)  # noqa: S310 -- HTTP(S) only
        with opener.open(req, timeout=5) as response:
            data = json.loads(response.read(1_048_576)) if read else None
            return response.status, data
    except HTTPError as error:
        error.close()
        return error.code, None
    except (OSError, ValueError, HTTPException):
        raise ProbeError("No usable response from the gateway.") from None


def success(status: int) -> bool:
    return 200 <= status < 300


def subscription(origin: str) -> None:
    status, _ = request(origin + "/", read=False)
    # The gateway need not implement a root route; do not make a paid call.
    if status >= 500:
        raise ProbeError(f"Subscription gateway returned HTTP {status}.")


def object_at(url: str, key: str | None = None) -> dict[str, Any]:
    status, data = request(url, key)
    if not success(status):
        raise ProbeError(f"Gateway returned HTTP {status}.")
    if not isinstance(data, dict):
        raise ProbeError("Gateway did not return a JSON object.")
    return data


def release(value: object) -> tuple[int, ...]:
    if isinstance(value, str) and re.fullmatch(
        r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", value
    ):
        return tuple(map(int, value.split(".")))
    raise ProbeError("Use a stable LiteLLM version (major.minor.patch).")


def readiness(origin: str, key: str, policy: dict[str, Any]) -> None:
    data = object_at(origin + "/health/readiness")
    if "litellm_version" not in data:
        data |= object_at(origin + "/health/readiness/details", key)
    if data.get("status") != "healthy":
        raise ProbeError("LiteLLM readiness does not report healthy.")
    floor = policy.get("min_litellm_version", MIN_VERSION)
    if release(data.get("litellm_version")) < release(floor):
        raise ProbeError(f"Upgrade LiteLLM to {floor} or later.")
    # Stock readiness may omit these settings. An explicit unsafe report wins
    # over the operator's declaration in the host connection.
    if (
        data.get(
            "fail_closed_budget_enforcement",
            policy.get("fail_closed_budget_enforcement"),
        )
        is not True
        or data.get("disable_budget_reservation", False) is not False
    ):
        raise ProbeError("Enable fail-closed budget enforcement and reservation.")


def endpoint(origin: str, spec: dict[str, Any], key: str | None) -> None:
    if spec["api"] == "passthrough":
        check = spec["check"]
        status, _ = request(origin + check["path"], key, check["method"], read=False)
    elif key:
        data = object_at(origin + "/v1/models", key).get("data")
        if not isinstance(data, list) or not all(
            isinstance(row, dict) and isinstance(row.get("id"), str) for row in data
        ):
            raise ProbeError("Gateway did not return a model list.")
        if sorted(row["id"] for row in data) != sorted(spec["models"]):
            raise ProbeError("Gateway model list differs from the tool's pin.")
        return
    else:
        status, _ = request(origin + "/v1/models", read=False)
    if key and not success(status):
        raise ProbeError(f"Tool check returned HTTP {status}.")
    if not key and status not in DENIED:
        raise ProbeError(f"Expected access to be denied, got HTTP {status}.")
