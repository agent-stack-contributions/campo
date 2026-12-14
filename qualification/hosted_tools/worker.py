"""Send the fixed qualification workload using the current worker's own grant."""

import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path
from threading import Barrier
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

TIMEOUT = 45
BODY_LIMIT = 1_048_576


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Gateway:
    def __init__(self, base: str, key: str) -> None:
        parsed = urlsplit(base)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.path.rstrip("/") != "/v1"
            or parsed.query
            or parsed.fragment
            or not key
        ):
            raise ValueError("Invalid worker grant.")
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.key = key

    def request(
        self, path: str, payload: dict[str, Any] | None = None
    ) -> tuple[int, Any, dict[str, str]]:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Expected a gateway path.")
        req = Request(  # noqa: S310 -- validated HTTP(S) gateway; no redirects/proxies
            self.origin + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={
                "Authorization": "Bearer " + self.key,
                "Content-Type": "application/json",
            },
        )
        opener = build_opener(ProxyHandler({}), NoRedirect())
        try:
            response = opener.open(req, timeout=TIMEOUT)
        except HTTPError as error:
            response = error
        with response:
            try:
                body = json.loads(response.read(BODY_LIMIT))
            except ValueError:
                body = None
            headers = dict(response.headers.items())
            return int(response.code), body, {k.lower(): v for k, v in headers.items()}

    def object(self, path: str) -> dict[str, Any]:
        status, body, _ = self.request(path)
        if status != 200 or not isinstance(body, dict):
            raise ValueError("Could not read gateway accounting.")
        return body

    def account(self) -> dict[str, Any]:
        # Relies on LiteLLM >= 1.113.1 /key/info and /team/info fields
        # (key_alias, team_info.max_budget, spend); a rename breaks accounting
        # readbacks, so re-test live /key/info and /team/info if swapping gateways.
        info = self.object("/key/info")["info"]
        team = info["team_id"]
        data = self.object("/team/info?" + urlencode({"team_id": team, "key_limit": 1}))
        details = data["team_info"]
        if details["team_id"] != team:
            raise ValueError("Gateway returned a different team.")
        budget = info.get("litellm_budget_table") or {}
        return {
            "alias": info["key_alias"],
            "team": team,
            "key_budget": info.get("max_budget") or budget.get("max_budget"),
            "parallel": info.get("max_parallel_requests")
            or budget.get("max_parallel_requests"),
            "team_budget": details["max_budget"],
            "spend": details["spend"],
        }

    def complete(self, payload: dict[str, Any]) -> dict[str, Any]:
        status, body, headers = self.request("/v1/chat/completions", payload)
        error = body.get("error") if isinstance(body, dict) else None
        # Matches LiteLLM >= 1.113.1 error.type / error.code == "budget_exceeded".
        # Re-test budget refusals against a live gateway if upgrading or swapping LiteLLM.
        budget = isinstance(error, dict) and any(
            error.get(field) == "budget_exceeded" for field in ("type", "code")
        )
        labels = None
        if status == 200:
            content = body["choices"][0]["message"]["content"]
            # Never return free-form model text to the host or evidence log.
            labels = [
                word if word in {"fruit", "tool"} else "invalid"
                for word in content.strip().lower().split()[:5]
            ]
        # Relies on LiteLLM >= 1.113.1 response headers; renaming or dropping
        # either yields None and fails run-record cost/call_id checks. Re-test
        # live completions if upgrading or swapping LiteLLM.
        call_id = headers.get("x-litellm-call-id")
        cost = headers.get("x-litellm-response-cost")
        return {
            "status": status,
            "budget": budget,
            "labels": labels,
            "call_id": call_id
            if call_id and re.fullmatch(r"[0-9a-f-]{36}", call_id)
            else None,
            "cost": cost if cost and re.fullmatch(r"[0-9.eE+-]{1,80}", cost) else None,
        }


def batch(
    gateway: Gateway, payload: dict[str, Any], count: int
) -> list[dict[str, Any]]:
    start = Barrier(count, timeout=TIMEOUT)

    def call(_: int) -> dict[str, Any]:
        start.wait()
        return gateway.complete(payload)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(call, range(count)))


def main() -> None:
    try:
        if os.getuid() == 0:
            raise ValueError("The workload must run under a worker UID.")
        env = import_module("dotenv").dotenv_values(
            Path(sys.argv[1]) / ".env", interpolate=False
        )
        gateway = Gateway(
            env["CAMPO_TOOL_PIPELINE_LLM_URL"] or "",
            env["CAMPO_TOOL_PIPELINE_LLM_KEY"] or "",
        )
        task = json.load(sys.stdin)
        match task["operation"]:
            case "account":
                result: Any = gateway.account()
            case "models":
                result = gateway.request("/v1/models")[0]
            case "batch":
                result = batch(gateway, task["payload"], task["count"])
            case "complete":
                result = gateway.complete(task["payload"])
            case _:
                raise ValueError("Unknown worker operation.")
        print(json.dumps(result, allow_nan=False))
    except Exception:
        # urllib and provider exceptions may contain credentials or request contents.
        sys.exit("Hosted tool worker check failed.")


if __name__ == "__main__":
    main()
