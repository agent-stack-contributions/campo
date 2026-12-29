"""Deployment access against a fake `kubectl` that enforces a small access policy."""

import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from control_plane.deploy_access import cli
from control_plane.deploy_access.kubernetes import Kubernetes

FAKE = """#!{python}
import json, os, pathlib, sys
state = pathlib.Path({state!r})
world = json.loads(state.read_text())
args = [a for a in sys.argv[1:] if not a.startswith("--")]
namespace = next(
    (a.split("=", 1)[1] for a in sys.argv if a.startswith("--namespace=")), ""
)
with open(state.with_name("calls"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
def forbidden():
    sys.exit('Error from server (Forbidden): user "bot" cannot do that')
if args[:2] == ["auth", "whoami"]:
    print(json.dumps({{"status": {{"userInfo": {{"username": "bot"}}}}}}))
elif args[:2] == ["auth", "can-i"]:
    if world.get("broken"):
        sys.exit("Unable to connect to the server")
    allowed = f"{{args[2]}} {{namespace}}/{{args[3].split('/')[1]}}" in world["allow"]
    print("yes" if allowed else "no")
    sys.exit(0 if allowed else 1)
elif args[0] == "get" and "/" not in args[1]:
    if namespace not in world["services"]:
        forbidden()
    names = world["services"][namespace]
    print(json.dumps({{"items": [{{"metadata": {{"name": n}}}} for n in names]}}))
elif args[0] == "get":
    name = args[1].split("/")[1]
    if f"get {{namespace}}/{{name}}" not in world["allow"]:
        forbidden()
    print(json.dumps({{"spec": {{"paused": name in world.get("paused", [])}}}}))
elif args[:2] == ["set", "image"]:
    if world.get("admission"):
        sys.exit(world["admission"])
    print("image updated")
"""

ALLOW = [
    "get staging/api",
    "patch staging/api",
    "get staging/web",
    "patch staging/web",
    "get production/web",
]


class Cluster:
    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.state = directory / "world.json"
        self.receipts = directory / "receipts"
        self.kubeconfig = directory / "kubeconfig"
        self.kubeconfig.write_text("synthetic")
        fake = directory / "bin" / "kubectl"
        fake.parent.mkdir()
        fake.write_text(FAKE.format(python=sys.executable, state=str(self.state)))
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", str(fake.parent))
        self.world: dict[str, object] = {
            "allow": list(ALLOW),
            "services": {"staging": ["web", "api"], "production": ["web"]},
        }
        self.save()

    def save(self, **changes: object) -> None:
        self.world.update(changes)
        self.state.write_text(json.dumps(self.world))

    def mutations(self) -> list[list[str]]:
        log = self.state.with_name("calls")
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        return [call for call in calls if "set" in call]


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cluster:
    return Cluster(tmp_path, monkeypatch)


Result = tuple[object, dict[str, Any]]
Capture = pytest.CaptureFixture[str]


def invoke(
    cluster: Cluster, capsys: Capture, action: str, environment: str, *extra: str
) -> Result:
    argv = [action, "--environment", environment]
    argv += ["--kubeconfig", str(cluster.kubeconfig), *extra]
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    return stopped.value.code, json.loads(capsys.readouterr().out)


def deploy(
    cluster: Cluster, capsys: Capture, environment: str, target: str = "web"
) -> Result:
    return invoke(
        cluster,
        capsys,
        "deploy",
        environment,
        *("--target", target, "--image", "app=registry.example/app:2"),
        *("--release-decision", "TASK-12", "--receipts", str(cluster.receipts)),
    )


def answers(target: dict[str, Any]) -> dict[str, str]:
    return {name: check["answer"] for name, check in target["capabilities"].items()}


def test_new_permitted_service_is_discovered_without_configuration(cluster, capsys):
    cluster.save(
        services={"staging": ["web", "api", "new"]},
        allow=[*ALLOW, "get staging/new", "patch staging/new"],
    )
    code, report = invoke(cluster, capsys, "list", "staging")
    assert code == 0
    assert report["identity"] == "bot"
    assert [t["target"] for t in report["targets"]] == ["api", "new", "web"]
    assert answers(report["targets"][1]) == {
        "read": "allowed",
        "build": "unknown",
        "deploy": "allowed",
    }


def test_visible_production_target_is_not_deployable(cluster, capsys):
    code, report = invoke(cluster, capsys, "check", "production", "--target", "web")
    assert code == cli.NOT_ALLOWED
    assert answers(report)["read"] == "allowed"
    assert report["capabilities"]["deploy"] == {
        "capability": "deploy",
        "answer": "denied",
        "provider_decision": "no",
        "missing": "patch deployments.apps/web in namespace production",
    }


def test_refused_discovery_names_the_missing_permission(cluster, capsys):
    code, report = invoke(cluster, capsys, "list", "controller")
    assert code == cli.NOT_ALLOWED
    assert report["discovery"]["answer"] == "denied"
    assert report["discovery"]["missing"] == (
        "list deployments.apps in namespace controller"
    )
    assert "Forbidden" in report["discovery"]["provider_decision"]


def test_failed_preflight_is_unknown_and_nothing_is_deployed(cluster, capsys):
    cluster.save(broken=True)
    code, receipt = deploy(cluster, capsys, "staging")
    assert code == cli.NOT_ALLOWED
    assert receipt["check"]["answer"] == "unknown"
    assert receipt["check"]["missing"] is None
    assert cluster.mutations() == []


def test_deploy_rechecks_and_keeps_a_private_receipt(cluster, capsys):
    code, receipt = deploy(cluster, capsys, "staging")
    assert (code, receipt["result"]) == (0, "accepted")
    path = Path(receipt["receipt"])
    assert json.loads(path.read_text()) == receipt
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(cluster.mutations()) == 1
    cluster.save(allow=[])  # access revoked since the last answer
    code, receipt = deploy(cluster, capsys, "staging")
    assert (code, receipt["result"]) == (cli.NOT_ALLOWED, "refused")
    assert len(cluster.mutations()) == 1


@pytest.mark.parametrize(
    ("changes", "result"),
    [
        ({"paused": ["web"]}, "held"),
        ({"allow": ["patch staging/web"]}, "refused"),  # can't look for a hold
    ],
)
def test_hold_or_unreadable_target_stops_the_deploy(cluster, capsys, changes, result):
    cluster.save(**changes)
    code, receipt = deploy(cluster, capsys, "staging")
    assert (code, receipt["result"]) == (cli.NOT_ALLOWED, result)
    assert cluster.mutations() == []


# The form `kubectl set image` gives a refused or failed patch.
PATCH_FAILED = "error: failed to patch image update to pod template: "
RULE = (
    'deployments.apps "web" is forbidden: User "bot" cannot patch resource '
    '"deployments" in API group "apps" in the namespace "staging"'
)
WEBHOOK = 'admission webhook "x.example" denied the request: '
POLICY = (
    "deployments.apps \"web\" is forbidden: ValidatingAdmissionPolicy 'x' with "
    "binding 'y' denied request: no"
)
PATCH = "patch deployments.apps/web in namespace staging"


@pytest.mark.parametrize(
    ("error", "result", "missing"),
    [
        (PATCH_FAILED + RULE, "denied", PATCH),
        (f"Error from server (Forbidden): {RULE}", "denied", PATCH),
        (PATCH_FAILED + WEBHOOK + "freeze", "denied", None),
        (f"Error from server: {WEBHOOK}freeze", "denied", None),
        (PATCH_FAILED + POLICY, "denied", None),
        (
            PATCH_FAILED + 'Internal error occurred: failed calling webhook "x": '
            "context deadline exceeded",
            "unconfirmed",
            None,
        ),
        ("Unable to connect to the server: i/o timeout", "unconfirmed", None),
    ],
)
def test_failed_deploy_keeps_the_provider_words(
    cluster, capsys, error, result, missing
):
    cluster.save(admission=error)
    code, receipt = deploy(cluster, capsys, "staging")
    assert (code, receipt["result"]) == (cli.FAILED, result)
    assert receipt["check"]["provider_decision"] == error
    assert receipt["check"]["missing"] == missing


def test_ambient_kubeconfig_is_never_used(tmp_path, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "admin"))
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(ValueError, match="no workload identity"):
        Kubernetes()
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    assert Kubernetes().environ["KUBECONFIG"] == "/dev/null"


@pytest.mark.parametrize(
    "extra",
    [
        ("--target", "--all"),
        ("--target=-A",),
        ("--target", "web", "--image=--all=x"),
    ],
)
def test_values_cannot_become_kubectl_options(cluster, extra):
    argv = ["deploy", "--environment", "staging", "--kubeconfig"]
    argv += [str(cluster.kubeconfig), "--release-decision", "TASK-12"]
    argv += ["--image", "app=x:1", "--receipts", str(cluster.receipts), *extra]
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code not in (0, None)
    assert not cluster.state.with_name("calls").exists() or cluster.mutations() == []
    assert not list(cluster.receipts.glob("*.json"))
