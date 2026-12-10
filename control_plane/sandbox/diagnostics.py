"""Keep evidence of a failed sandbox update on the host before anything is restored."""

import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import settings

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

# Read-only. Runs as root in the guest so it can read every container and volume.
GUEST_REPORT = r"""
section() { printf '\n===== %s =====\n' "$*"; }
section recipe errors
grep -E -A3 '\[ERROR\]|fatal: \[|FAILED!' /home/campo.guest/.local/share/campo/logs/recipe.log 2>&1 | tail -n 60
section disk
df -h / /home 2>&1
section releases
ls -la /home/campo.guest/.local/share/campo/releases 2>&1
section containers
docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' 2>&1
section images
docker images --format '{{.Repository}}:{{.Tag}}\t{{.ID}}\t{{.CreatedSince}}' 2>&1
for name in $(docker ps -a --format '{{.Names}}' | grep -E 'hermes|slot|board|server'); do
    section "container $name"
    docker inspect --format \
        'image={{.Image}} status={{.State.Status}} exit={{.State.ExitCode}} restarts={{.RestartCount}} error={{.State.Error}}' \
        "$name" 2>&1
    docker logs --tail 80 "$name" 2>&1
    section "supervisor $name"
    docker exec "$name" sh -c \
        'for s in /run/service/* /run/hermes-service/*; do [ -d "$s" ] && echo "$s: $(s6-svstat "$s" 2>&1)"; done' \
        2>&1
    docker exec "$name" sh -c '
        for p in /opt/data/profiles/*; do
            [ -d "$p" ] || continue
            name=${p##*/}
            printf "\n----- profile %s -----\n" "$name"
            cat "$p/gateway_state.json" 2>/dev/null; echo
            tail -n 5 "$p/gateway-starts.log" 2>/dev/null
            tail -n 60 "$p/logs/gateway.log" 2>/dev/null
            tail -n 20 "$p/logs/gateway-exit-diag.log" 2>/dev/null
            tail -n 40 "/opt/data/logs/gateways/$name/current" 2>/dev/null
            printf "\n----- config %s -----\n" "$name"
            cat "$p/config.yaml" 2>/dev/null
            printf "\n----- environment names %s -----\n" "$name"
            sed -n "s/=.*//p" "$p/.env" 2>/dev/null
        done' 2>&1
done
true
"""
SECRET = re.compile(
    r"(?im)^(\s*[\w.-]*(?:key|token|secret|password|passwd|authorization|cookie)[\w.-]*"
    r"\s*[:=]\s*)(?!null\b|\"\"|''|$)\S.*$"
)
CREDENTIAL = re.compile(r"\b(?:sk-ant-[\w-]+|sk-[\w-]{16,}|Bearer\s+\S+|ghp_\w+)")


def redact(text: str) -> str:
    """Drop secret values while keeping the names that explain a failure."""
    text = SECRET.sub(lambda match: match.group(1) + "<redacted>", text)
    return CREDENTIAL.sub("<redacted>", text)


def directory(lab: "Sandbox", now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    path = lab.state.parent / "diagnostics" / f"{lab.name}-{stamp}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def collect(lab: "Sandbox", journal: dict[str, Any], error: BaseException) -> Path:
    """Save the failure and the guest's state before a restore can erase them."""
    path = directory(lab)
    summary = [
        f"operation: {journal.get('mode')}",
        f"target revision: {journal.get('target', {}).get('revision')}",
        f"error: {error}",
    ]
    output = getattr(error, "output", None) or getattr(error, "stderr", None)
    if isinstance(output, bytes):
        summary.append("output:\n" + output.decode(errors="replace")[-4000:])
    (path / "summary.txt").write_text(redact("\n".join(summary)) + "\n")
    settings.atomic_json(
        path / "target.json", redact_mapping(journal.get("target", {}))
    )
    try:
        report = lab.guest("sudo", "sh", "-c", GUEST_REPORT, capture=True)
        text = report.decode(errors="replace")
    except (OSError, subprocess.SubprocessError, RuntimeError) as failure:
        text = f"The guest report could not be collected: {failure}\n"
    (path / "guest.txt").write_text(redact(text))
    cause = guest_error(text)
    if cause:
        with (path / "summary.txt").open("a") as summary_file:
            summary_file.write(redact(f"guest error: {cause}") + "\n")
    return path


GUEST_ERROR = re.compile(
    r"^\[ERROR\]: (?:Task failed: )?(?:Module failed: )?(.+)$", re.M
)
FATAL = re.compile(r'^fatal: \[[^]]+\]: FAILED! => .*?"msg": "((?:[^"\\]|\\.)*)"', re.M)


def guest_error(report: str) -> str | None:
    """The first error the guest recipe reported, if the report holds one."""
    section = report.partition("===== recipe errors =====")[2]
    section = section.partition("\n===== ")[0]
    match = GUEST_ERROR.search(section) or FATAL.search(section)
    return match.group(1).strip()[:500] if match else None


def redact_mapping(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "<redacted>"
            if re.search(r"(?i)key|token|secret|password", str(key))
            and not str(key).endswith("_file")
            else redact_mapping(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_mapping(item) for item in value]
    return value


def failure_line(error: BaseException, evidence: Path | None = None) -> str:
    """The guest's own error when diagnostics found one, else the error's first line."""
    summary = evidence / "summary.txt" if evidence else None
    if summary and summary.is_file():
        for line in summary.read_text().splitlines():
            if line.startswith("guest error: "):
                return line.removeprefix("guest error: ")
    text = str(error)
    text = re.sub(
        r"Command '\[.*?\]' returned", "A guest command returned", text, flags=re.S
    )
    return text.splitlines()[0][:500] if text else type(error).__name__


RELEASES = "/home/campo.guest/.local/share/campo/releases"
# Keep a release that any container still mounts, whatever the state file says.
REMOVE_UNUSED_RELEASE = r"""
release="$1"
if docker ps -aq | xargs -r docker inspect --format '{{range .Mounts}}{{.Source}} {{end}}' \
        | tr ' ' '\n' | grep -q "/releases/$release/"; then
    echo "kept: in use"
    exit 0
fi
rm -rf --one-file-system "$2/$release"
echo removed
"""


def remove_release(lab: "Sandbox", revision: str, applied: str | None) -> None:
    """Delete the release a failed update staged before its snapshot.

    The snapshot is taken after staging, so restoring it keeps the staged files.
    Repeated failed attempts would otherwise fill the guest disk.
    """
    if revision == applied or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return
    try:
        result = lab.guest(
            "sudo",
            "sh",
            "-c",
            REMOVE_UNUSED_RELEASE,
            "sh",
            revision,
            RELEASES,
            capture=True,
        )
    except (OSError, subprocess.SubprocessError, RuntimeError) as failure:
        print(f"Could not remove the failed release {revision}: {failure}", flush=True)
        return
    if result.strip() == b"removed":
        print(
            f"Removed the staged files of the failed release {revision[:12]}.",
            flush=True,
        )
