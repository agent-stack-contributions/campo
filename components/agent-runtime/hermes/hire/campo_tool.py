#!/opt/hermes/.venv/bin/python -I
"""Read a worker's hosted-tool allowance or run a command with that grant."""

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from http.client import HTTPException
from typing import Any, NamedTuple
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
BEARER = re.compile(r"[!-~]+")
MAX_BODY = 1_048_576


class ToolError(RuntimeError):
    """A diagnostic safe to show without including credentials or gateway data."""


class Grant(NamedTuple):
    url: str
    origin: str
    key: str
    api: str | None


def gateway_origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if (
            re.search(r"[\x00-\x20\x7f\\]", url)
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.port == 0
            or "?" in url
            or "#" in url
        ):
            raise ValueError
    except ValueError:
        raise ToolError("The tool grant has an invalid gateway URL.") from None
    return f"{parsed.scheme}://{parsed.netloc}"


def grant(name: str | None, env: Mapping[str, str]) -> Grant:
    api: str | None
    if name is None:
        url_var, key_var = "CAMPO_WORKLOAD_BASE_URL", "CAMPO_WORKLOAD_API_KEY"
        api = "openai"
    else:
        if not SLUG.fullmatch(name):
            raise ToolError("Use a tool name with lowercase letters, digits or dashes.")
        prefix = "CAMPO_TOOL_" + name.upper().replace("-", "_")
        url_var, key_var = prefix + "_URL", prefix + "_KEY"
        api = env.get(prefix + "_API")
    url, key = env.get(url_var), env.get(key_var)
    if not url or not key or not BEARER.fullmatch(key):
        raise ToolError("This worker has no usable grant for the requested tool.")
    return Grant(url, gateway_origin(url), key, api)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def lookup(tool: Grant, path: str) -> tuple[dict[str, Any], list[str]]:
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        req = Request(  # noqa: S310 -- grant URL has been checked; no redirects
            tool.origin + path, headers={"Authorization": f"Bearer {tool.key}"}
        )
        with opener.open(req, timeout=5) as response:
            body = response.read(MAX_BODY + 1)
            remaining = [
                value
                for header, value in response.headers.items()
                if header.lower().startswith("x-litellm-key-remaining-requests-")
                and re.fullmatch(r"[0-9]{1,12}", value)
            ]
        if len(body) <= MAX_BODY:
            data = json.loads(body, parse_float=Decimal)
            if isinstance(data, dict):
                return data, remaining
    except HTTPError as error:
        error.close()
        if error.code in {401, 403}:
            raise ToolError("The gateway denied this worker's grant.") from None
        if error.code == 429:
            raise ToolError(
                "The gateway rate-limited the budget check (HTTP 429)."
            ) from None
        raise ToolError(f"The gateway returned HTTP {error.code}.") from None
    except (OSError, ValueError, HTTPException, DecimalException, RecursionError):
        pass
    raise ToolError("The gateway did not return usable budget information.")


def field(info: dict[str, Any], name: str) -> Any:
    nested = info.get("litellm_budget_table")
    value = info.get(name)
    return nested.get(name) if value is None and isinstance(nested, dict) else value


def money(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ToolError("The gateway did not report a usable spend or ceiling.")
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0 or amount.adjusted() > 18:
        raise ToolError("The gateway did not report a usable spend or ceiling.")
    return amount


def timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, str):
            date = datetime.fromisoformat(value)
            return date if date.tzinfo else date.replace(tzinfo=UTC)
    except ValueError:
        pass
    raise ToolError("The gateway did not report a usable budget date.")


def dollars(label: str, info: dict[str, Any]) -> str:
    spend, ceiling = money(info.get("spend")), money(field(info, "max_budget"))
    if not ceiling:
        raise ToolError("The gateway did not report a positive budget ceiling.")
    reset = timestamp(field(info, "budget_reset_at"))
    return (
        f"{label}: spend {spend}, ceiling {ceiling}, "
        f"remaining {max(Decimal(0), ceiling - spend)} USD; "
        f"reset {reset.isoformat() if reset else 'not reported'}"
    )


def active_row(payload: dict[str, Any], row: str) -> dict[str, Any]:
    info = payload.get(row)
    if not isinstance(info, dict):
        raise ToolError("The gateway did not return usable budget information.")
    expires = timestamp(info.get("expires"))
    if info.get("blocked") not in (False, None) or (
        expires is not None and expires <= datetime.now(UTC)
    ):
        raise ToolError("The gateway grant is blocked or expired.")
    return info


def rate(info: dict[str, Any], name: str) -> str:
    value = field(info, name)
    return str(value) if type(value) is int and value >= 0 else "not reported"


def paid_budget(tool: Grant) -> list[str]:
    payload, key_headers = lookup(tool, "/key/info")
    info = active_row(payload, "info")
    team = info.get("team_id")
    if not isinstance(team, str) or not team.strip():
        raise ToolError("The gateway did not report a project team for this grant.")
    query = urlencode({"team_id": team, "key_limit": 1})
    payload, team_headers = lookup(tool, "/team/info?" + query)
    project = active_row(payload, "team_info")
    if project.get("team_id") != team:
        raise ToolError("The gateway returned a different project team.")
    parallel = rate(info, "max_parallel_requests")
    headers = key_headers + team_headers
    remaining = str(min(map(int, headers))) if headers else "not reported"
    return [
        dollars("Paid key", info),
        dollars("Paid project team", project),
        f"Rate: RPM {rate(info, 'rpm_limit')}, TPM {rate(info, 'tpm_limit')}, "
        f"parallel limit {parallel}; remaining requests (lowest reported): {remaining}",
        "Unpriced or pass-through requests may exceed the budget by up to the parallel "
        "request limit times the cost of one request, plus spend not yet settled. "
        "A dollar bound requires a known maximum cost per request.",
    ]


def budget(tool: Grant) -> None:
    if tool.api == "subscription":
        print(
            "Subscription: no dollar budget. Recent HTTP 429s and remaining requests "
            "are not available from this check. Check the tool's own responses."
        )
        return
    print("\n".join(paid_budget(tool)))


def run(tool: Grant, command: Sequence[str], env: Mapping[str, str]) -> int:
    child = dict(env) | {"OPENAI_BASE_URL": tool.url, "OPENAI_API_KEY": tool.key}
    try:
        status = subprocess.run(command, env=child, check=False).returncode  # noqa: S603
    except FileNotFoundError:
        print("campo-tool: Child command not found.", file=sys.stderr)
        return 127
    except (OSError, ValueError):
        print("campo-tool: Could not start the child command.", file=sys.stderr)
        return 126
    return status if status >= 0 else 128 - status


def run_args(args: Sequence[str]) -> tuple[str | None, Sequence[str]]:
    if len(args) >= 2 and args[0] == "--":
        return None, args[1:]
    if len(args) >= 3 and args[1] == "--":
        return args[0], args[2:]
    raise ToolError("Use campo-tool run [name] -- command [arguments].")


def main(args: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if args is None else args)
    parser = argparse.ArgumentParser(
        prog="campo-tool",
        usage="%(prog)s budget [name] | %(prog)s run [name] -- command",
        description="Use a hosted-tool grant. Omit the name to use the workload grant.",
    )
    if args in ([], ["-h"], ["--help"], ["run", "--help"], ["budget", "--help"]):
        parser.print_help()
        return 0
    try:
        if args[0] == "budget" and len(args) <= 2:
            budget(grant(args[1] if len(args) == 2 else None, os.environ))
            return 0
        if args[0] == "run":
            name, command = run_args(args[1:])
            return run(grant(name, os.environ), command, os.environ)
        raise ToolError(
            "Use campo-tool budget [name] or campo-tool run [name] -- command."
        )
    except ToolError as error:
        print(f"campo-tool: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
