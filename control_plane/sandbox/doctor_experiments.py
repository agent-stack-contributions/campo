"""Check MLflow experiment tracking health and research-zone isolation."""

import json
from pathlib import Path
from subprocess import TimeoutExpired

from control_plane.sandbox import experiments, team, vault
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.services import container, docker

UNREACHABLE_PROBE = (
    "import socket, sys; "
    "host, port = sys.argv[1], int(sys.argv[2]); "
    "s = socket.socket(); s.settimeout(2); "
    "rc = s.connect_ex((host, port)); s.close(); "
    'print("reachable" if rc == 0 else "blocked")'
)


def health_result() -> Result:
    try:
        target = container("paperclip", experiments.SERVICE)
        docker(
            "exec",
            target,
            "python",
            "-c",
            "import urllib.request; "
            f'urllib.request.urlopen("http://127.0.0.1:{experiments.PORT}/health")',
            timeout=8,
        )
    except (OSError, RuntimeError, TimeoutExpired):
        return Result(
            "experiments",
            "mlflow service",
            False,
            "MLflow health endpoint unavailable",
            "Check the mlflow service.",
        )
    return Result("experiments", "mlflow service", True, "healthy")


def research_isolation_results(private: Path) -> list[Result]:
    overlay_path = private / "paperclip.compose.json"
    if not overlay_path.is_file():
        return []
    overlay = json.loads(overlay_path.read_text())
    results: list[Result] = []
    for uid, _, _ in team.slots(private):
        service = f"slot-{uid}"
        spec = overlay.get("services", {}).get(service, {})
        zone = spec.get("labels", {}).get(vault.ZONE_LABEL, "private")
        if zone != "research":
            continue
        subject = f"{service} (research, UID {uid})"
        try:
            outcome = docker(
                "exec",
                "--user",
                str(uid),
                container("paperclip", service),
                "/opt/hermes/.venv/bin/python",
                "-I",
                "-c",
                UNREACHABLE_PROBE,
                experiments.SERVICE,
                str(experiments.PORT),
                timeout=8,
            ).strip()
        except (OSError, RuntimeError, TimeoutExpired):
            results.append(
                Result(
                    "experiments",
                    subject,
                    False,
                    "could not verify MLflow isolation from research worker",
                    "Check that the research worker container is running.",
                )
            )
            continue
        if outcome == "blocked":
            results.append(
                Result("experiments", subject, True, "mlflow unreachable from research")
            )
        else:
            results.append(
                Result(
                    "experiments",
                    subject,
                    False,
                    "mlflow reachable from research worker",
                    "Keep research workers off the private team network and omit MLFLOW_TRACKING_* env vars.",
                )
            )
    return results


def results(private: Path) -> list[Result]:
    if not experiments.active_services(private):
        return []
    return [health_result(), *research_isolation_results(private)]
