"""Check the A1 Runner VM launcher and the execution verifier enrollment."""

import argparse
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any, cast

import pytest

from campo_app.sandbox import actions, cli, forge, runner_enroll, runner_vm, testenv
from campo_app.sandbox.services import ApiError

ROOT = Path(__file__).resolve().parents[1]
CHECK_ID = "sha256:" + "c" * 64
BASE_ID = "sha256:" + "b" * 64
TAGS = {"campo-offline": "campo-check:pinned", "campo-lan": "campo-runner-base:pinned"}
IDS = {"campo-offline": CHECK_ID, "campo-lan": BASE_ID}
RUNNERS = [
    {"label": label, "id": index, "uuid": f"uuid-{label}", "token": f"reg-{label}"}
    for index, label in enumerate(actions.LABELS, 1)
]


def test_runner_nic_has_no_inbound_path_and_one_forgejo_relay():
    nic = testenv.network(None, None, 3000).split(",")
    assert "restrict=on" in nic
    assert not any(item.startswith("hostfwd=") for item in nic)
    assert [item for item in nic if item.startswith("guestfwd=")] == [
        "guestfwd=tcp:192.168.5.2:3000-cmd:/usr/bin/nc -w 15 127.0.0.1 3000"
    ]
    with_packages = testenv.network(None, 18443, 3000)
    assert with_packages.count("guestfwd=") == 2
    assert "hostfwd=" not in with_packages


def qemu_command(monkeypatch, tmp_path, **size):
    calls = []
    monkeypatch.setattr(testenv, "run", lambda _d, *args, **_k: calls.append(args))
    (tmp_path / "environment.json").write_text(
        json.dumps({"id": "a" * 32, "role": "runner"})
    )
    testenv.start_qemu(tmp_path, testenv.network(None, None, 3000), **size)
    return list(calls[0])


def test_the_runner_shares_the_test_vm_qemu_path_at_its_own_size(monkeypatch, tmp_path):
    command = qemu_command(
        monkeypatch,
        tmp_path,
        cpus=2,
        memory_gib=4,
        drives=("if=virtio,format=raw,readonly=on,file=runner.tar",),
    )
    assert f"--unit=campo-runner-{'a' * 32}.service" in command
    assert command[command.index("-smp") + 1] == "2"
    assert command[command.index("-m") + 1] == "4G"
    assert "--property=MemoryMax=6G" in command
    assert "if=virtio,format=raw,readonly=on,file=runner.tar" in command
    assert any(
        item.startswith("on,obsolete=deny,elevateprivileges=allow") for item in command
    )


def test_the_test_role_keeps_its_size(monkeypatch, tmp_path):
    command = qemu_command(monkeypatch, tmp_path)
    assert command[command.index("-smp") + 1] == "3"
    assert command[command.index("-m") + 1] == "8G"
    assert "--property=MemoryMax=10G" in command


def test_a_role_cannot_exceed_the_shared_vm_budget(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="budget"):
        qemu_command(monkeypatch, tmp_path, cpus=4)


def test_each_lane_runs_one_label_and_offline_has_no_network():
    configs = {
        runner["label"]: runner_vm.runner_config(3000, runner, TAGS)
        for runner in RUNNERS
    }
    assert configs["campo-offline"]["container"]["network"] == "none"
    assert configs["campo-lan"]["container"]["network"] == ""
    for label, config in configs.items():
        (connection,) = config["server"]["connections"].values()
        assert connection["url"] == "http://192.168.5.2:3000"
        assert connection["labels"] == [f"{label}:docker://{TAGS[str(label)]}"]
        assert connection["token_url"] == f"file:/opt/campo-runner/{label}.token"
        assert config["container"]["privileged"] is False
        assert config["container"]["docker_host"] == "-"
        assert config["container"]["valid_volumes"] == ["campo-check-*"]
    assert "ubuntu" not in json.dumps(configs)


def test_the_seed_has_no_login_and_verifies_before_starting():
    seed = runner_vm.seed_config(
        3000, RUNNERS, {"tags": TAGS, "ids": IDS}, "f" * 64, None
    )
    assert "users" not in seed
    assert seed["ssh_pwauth"] is False
    files = {item["path"]: item for item in seed["write_files"]}
    for label in actions.LABELS:
        assert files[f"/opt/campo-runner/{label}.token"]["permissions"] == "0600"
        assert files[f"/opt/campo-runner/{label}.yml"]["permissions"] == "0600"
    script = files["/usr/local/sbin/campo-runner-boot"]["content"]
    start = script.index("systemctl enable")
    assert script.index("f" * 64 + "  /opt/campo-runner/forgejo-runner") < start
    for lane in actions.LABELS:
        assert script.index(f'= "{IDS[lane]}" ] || fail "image {lane}"') < start
        assert f"campo-runner@{lane}.service" in script
    assert seed["runcmd"][-1] == ["/usr/local/sbin/campo-runner-boot"]
    assert "VERIFIER_TOKEN" not in json.dumps(seed)


def test_the_binary_must_match_the_catalog_pin(tmp_path):
    binary = tmp_path / "forgejo-runner"
    binary.write_bytes(b"runner")
    pin = {"version": "v13.2.0", "sha256": hashlib.sha256(b"runner").hexdigest()}
    runner_vm.payload(tmp_path / "runner.tar", binary, pin)
    assert (tmp_path / "runner.tar").stat().st_size % 512 == 0
    with tarfile.open(tmp_path / "runner.tar") as bundle:
        (member,) = bundle.getmembers()
        assert (member.name, member.mode) == ("forgejo-runner", 0o755)
    with pytest.raises(ValueError, match="does not match"):
        runner_vm.payload(tmp_path / "bad.tar", binary, pin | {"sha256": "0" * 64})


def test_the_catalog_runner_pin_is_read():
    pin = runner_vm.runner_pin()
    assert pin["version"] == "v13.2.0"
    assert len(pin["sha256"]) == 64


def docker_archive(
    path: Path,
    manifest: list[dict[str, Any]],
    index: dict[str, Any] | None = None,
) -> Path:
    with tarfile.open(path, "w") as bundle:
        for name, payload in (("manifest.json", manifest), ("index.json", index)):
            if payload is None:
                continue
            data = json.dumps(payload).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return path


def test_image_tags_come_from_the_archive_for_each_pinned_id(tmp_path):
    archive = docker_archive(
        tmp_path / "images.tar",
        [
            {"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": [TAGS["campo-offline"]]},
            {"Config": f"{'b' * 64}.json", "RepoTags": [TAGS["campo-lan"]]},
        ],
    )
    assert runner_vm.image_tags(archive, IDS) == TAGS


def test_image_tags_also_accepts_oci_index_digests(tmp_path):
    archive = docker_archive(
        tmp_path / "oci.tar",
        [
            {"Config": f"blobs/sha256/{'1' * 64}", "RepoTags": [TAGS["campo-offline"]]},
            {"Config": f"blobs/sha256/{'2' * 64}", "RepoTags": [TAGS["campo-lan"]]},
        ],
        index={
            "manifests": [
                {
                    "digest": CHECK_ID,
                    "annotations": {
                        "io.containerd.image.name": f"docker.io/library/{TAGS['campo-offline']}"
                    },
                },
                {
                    "digest": BASE_ID,
                    "annotations": {
                        "io.containerd.image.name": f"docker.io/library/{TAGS['campo-lan']}"
                    },
                },
            ]
        },
    )
    assert runner_vm.image_tags(archive, IDS) == TAGS


@pytest.mark.parametrize(
    "manifest",
    [
        [{"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": ["campo-check:pinned"]}],
        [
            {"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": ["a:1", "b:2"]},
            {"Config": f"blobs/sha256/{'b' * 64}", "RepoTags": ["c:3"]},
        ],
        [
            {"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": None},
            {"Config": f"blobs/sha256/{'b' * 64}", "RepoTags": ["c:3"]},
        ],
    ],
)
def test_an_archive_without_one_tag_per_pinned_image_is_refused(tmp_path, manifest):
    with pytest.raises(ValueError, match="exactly one"):
        runner_vm.image_tags(docker_archive(tmp_path / "images.tar", manifest), IDS)


@pytest.mark.parametrize(
    ("recorded", "problem"),
    [("unbuilt", "Record the built"), ("sha256:" + "d" * 64, "does not match")],
)
def test_the_check_image_follows_a_recorded_pin(
    monkeypatch, tmp_path, recorded, problem
):
    pin = tmp_path / "check-image.yml"
    pin.write_text(f"check_image:\n  image_id: {recorded}\n")
    monkeypatch.setattr(runner_vm, "CHECK_PIN", pin)
    with pytest.raises(ValueError, match=problem):
        runner_vm.check_image_id(CHECK_ID)
    pin.write_text(f"check_image:\n  image_id: {CHECK_ID}\n")
    assert runner_vm.check_image_id(CHECK_ID) == CHECK_ID
    with pytest.raises(ValueError, match="full image ID"):
        runner_vm.check_image_id("campo-check:latest")


def test_a_pin_bump_marks_the_runner_stale(monkeypatch, tmp_path):
    monkeypatch.setattr(runner_vm, "CHECK_PIN", tmp_path / "missing.yml")
    pin = runner_vm.runner_pin()
    assert runner_vm.stale({"runner_sha256": pin["sha256"]}) == []
    assert runner_vm.stale({"runner_sha256": "0" * 64}) == [
        f"forgejo-runner pin is now {pin['version']}"
    ]


def test_opting_in_is_refused_off_x86_64_linux():
    conf = actions.parse({"repositories": ["demo"]})
    with pytest.raises(ValueError, match="x86-64 Linux"):
        actions.require_runner_host(conf, "darwin", "arm64")
    with pytest.raises(ValueError, match="x86-64 Linux"):
        actions.require_runner_host(conf, "linux", "aarch64")
    assert actions.require_runner_host(conf, "linux", "x86_64") == conf
    off = actions.parse({})
    assert actions.require_runner_host(off, "darwin", "arm64") == off


def parsed(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> argparse.Namespace:
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr("sys.argv", ["campo", "sandbox", *argv])
    monkeypatch.setattr(cli, "operate", lambda _parser, args: seen.append(args))
    cli.main()
    return seen[0]


def test_the_cli_offers_runner_create_with_pinned_inputs(monkeypatch):
    args = parsed(
        monkeypatch,
        [
            "runner",
            "create",
            "lab",
            "demo",
            "disk.qcow2",
            "--runner-binary",
            "forgejo-runner",
            "--images",
            "images.tar",
            "--check-image-id",
            CHECK_ID,
            "--base-image-id",
            BASE_ID,
        ],
    )
    assert (args.action, args.runner_action, args.repository) == (
        "runner",
        "create",
        "demo",
    )
    assert parsed(monkeypatch, ["runner", "destroy", "lab", "--withdraw"]).withdraw


def test_the_runner_vm_is_destroyed_before_its_sandbox(tmp_path):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"instance_id": "abc"}))
    runner_vm.directory(lab).mkdir()
    with pytest.raises(RuntimeError, match="Runner VM first"):
        lab.destroy()


def test_destroy_stops_the_vm_before_deleting_registrations(monkeypatch, tmp_path):
    order = []
    target = tmp_path / "runner"
    target.mkdir()
    (target / "environment.json").write_text(json.dumps({"repository": "demo"}))

    class Lab:
        def instance_status(self):
            return "Running"

    monkeypatch.setattr(testenv, "remove", lambda path: order.append("vm"))
    monkeypatch.setattr(runner_vm, "operation", lambda _lab, _alias: "op")
    monkeypatch.setattr(
        runner_vm, "enroll", lambda _lab, request: order.append(request["action"])
    )
    runner_vm.destroy(cast(Any, Lab()), target, withdraw=False)
    runner_vm.destroy(cast(Any, Lab()), target, withdraw=True)
    assert order == ["vm", "unregister", "vm", "withdraw"]


def test_no_repository_is_hardcoded():
    for module in ("runner_vm.py", "runner_enroll.py"):
        text = (ROOT / "campo_app/sandbox" / module).read_text()
        assert "campo-team/campo" not in text
        assert "ubuntu-" not in text


class FakeForge:
    """A Forgejo API double with just the routes enrollment uses."""

    origin = "http://127.0.0.1:3000"

    def __init__(
        self, *, verifier: dict[str, Any] | None = None, permission: str = "none"
    ) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.user = verifier
        self.permission = permission
        self.tokens = [{"id": 7, "name": "old"}]
        self.runners = [
            {"id": 3, "name": "old-runner", "labels": [], "status": "offline"}
        ]
        self.secrets: dict[str, str] = {}
        self.authenticated: list[str] = []

    def authenticate(self, user: str, _password: str) -> None:
        self.authenticated.append(user)

    def object(self, path: str) -> dict[str, Any]:
        result = self.call(path)
        assert isinstance(result, dict)
        return result

    def call(self, path: str, body: Any = None, *, method: str | None = None) -> Any:  # noqa: C901, PLR0912
        method = method or ("GET" if body is None else "POST")
        self.calls.append((method, path, body))
        repo = "/api/v1/repos/owner/demo"
        if path == "/api/v1/users/campo-verifier" and method == "GET":
            if self.user is None:
                raise ApiError(path, 404)
            return self.user
        if path == "/api/v1/admin/users" and method == "POST":
            self.user = {"login": body["username"], "full_name": body["full_name"]}
            return self.user
        if path == f"{repo}/collaborators/campo-verifier/permission":
            return {"permission": self.permission}
        if path == "/api/v1/users/campo-verifier/tokens":
            if method == "GET":
                return list(self.tokens)
            token_id = 8 + len(self.tokens)
            self.tokens.append({"id": token_id})
            scope = body["scopes"][0].split(":", 1)[0]
            return {"id": token_id, "sha1": f"{scope}-token-value"}
        if path.startswith("/api/v1/users/campo-verifier/tokens/"):
            removed = int(path.rsplit("/", 1)[1])
            self.tokens = [t for t in self.tokens if t["id"] != removed]
            return None
        if path == f"{repo}/actions/runners" and method == "GET":
            return list(self.runners)
        if path == f"{repo}/actions/runners":
            index = len(self.calls)
            row = {"id": index, "uuid": f"u{index}", "token": f"t{index}"}
            self.runners.append(
                {"id": index, "name": body["name"], "labels": [], "status": "offline"}
            )
            return row
        if path.startswith(f"{repo}/actions/runners/"):
            self.runners = [
                r for r in self.runners if f"/{r['id']}" != path[len(repo) + 16 :]
            ]
            return None
        if path.startswith(f"{repo}/actions/secrets/"):
            if method == "DELETE":
                self.secrets.pop(path.rsplit("/", 1)[1], None)
            else:
                self.secrets[path.rsplit("/", 1)[1]] = body["data"]
            return None
        return None


def enrolled(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeForge,
    action: str = "enroll",
    instance: str = "0a1b2c3d",
) -> dict[str, Any]:
    monkeypatch.setattr(runner_enroll, "Api", lambda _origin: fake)
    monkeypatch.setattr(
        runner_enroll,
        "repository",
        lambda api, alias, op: forge.Repository(api, alias, op, actions=True),
    )
    return runner_enroll.handle(
        cast(Any, fake),
        {"action": action, "alias": "demo", "operation": "op", "instance": instance},
    )


def test_enrollment_creates_the_verifier_and_stores_its_token_only_as_a_secret(
    monkeypatch,
):
    fake = FakeForge()
    result = enrolled(monkeypatch, fake)
    created = next(
        body for method, path, body in fake.calls if path == "/api/v1/admin/users"
    )
    assert created["username"] == "campo-verifier"
    assert created["full_name"] == runner_enroll.VERIFIER_NAME
    issued = [
        body
        for method, path, body in fake.calls
        if path == "/api/v1/users/campo-verifier/tokens" and method == "POST"
    ]
    assert [item["scopes"] for item in issued] == [
        ["write:repository"],
        ["read:repository"],
    ]
    assert all(
        item["repositories"] == [{"owner": "owner", "name": "demo"}] for item in issued
    )
    assert fake.secrets == {
        "VERIFIER_TOKEN": "write-token-value",
        "READ_TOKEN": "read-token-value",
    }
    assert len(fake.tokens) == 2
    assert all(token["id"] != 7 for token in fake.tokens)
    assert "write-token-value" not in json.dumps(result)
    assert "read-token-value" not in json.dumps(result)
    assert fake.authenticated == ["campo-verifier"]
    assert [runner["label"] for runner in result["runners"]] == list(actions.LABELS)
    assert [runner["name"] for runner in fake.runners] == [
        f"{label}-0a1b2c3d" for label in actions.LABELS
    ]


def test_enrollment_refuses_to_adopt_a_foreign_account(monkeypatch):
    fake = FakeForge(verifier={"login": "campo-verifier", "full_name": "Somebody"})
    with pytest.raises(RuntimeError, match="refusing to adopt"):
        enrolled(monkeypatch, fake)
    assert fake.secrets == {}


@pytest.mark.parametrize("permission", ["write", "admin", "owner"])
def test_the_verifier_cannot_be_an_author_or_merger(monkeypatch, permission):
    fake = FakeForge(
        verifier={"login": "campo-verifier", "full_name": runner_enroll.VERIFIER_NAME},
        permission=permission,
    )
    with pytest.raises(RuntimeError, match="can't also be the execution verifier"):
        enrolled(monkeypatch, fake)
    assert fake.secrets == {}


def test_readiness_needs_both_lanes_online_with_their_own_labels(monkeypatch):
    fake = FakeForge()
    fake.runners = [
        {
            "id": 1,
            "name": "campo-offline-0a1b2c3d",
            "labels": ["campo-offline"],
            "status": "idle",
        },
        {
            "id": 2,
            "name": "campo-lan-0a1b2c3d",
            "labels": [{"name": "campo-lan"}],
            "status": "active",
        },
    ]
    assert enrolled(monkeypatch, fake, "status")["ready"] is True
    fake.runners[1]["status"] = "offline"
    assert enrolled(monkeypatch, fake, "status")["ready"] is False
    fake.runners[1] |= {"status": "idle", "labels": ["ubuntu-latest"]}
    assert enrolled(monkeypatch, fake, "status")["ready"] is False
    fake.runners[1]["labels"] = ["campo-lan"]
    fake.runners.append(
        {"id": 9, "name": "stray", "labels": ["campo-lan"], "status": "idle"}
    )
    assert enrolled(monkeypatch, fake, "status")["ready"] is False


def test_withdraw_removes_registrations_secret_and_tokens(monkeypatch):
    fake = FakeForge(
        verifier={"login": "campo-verifier", "full_name": runner_enroll.VERIFIER_NAME}
    )
    fake.secrets = {"VERIFIER_TOKEN": "x", "READ_TOKEN": "y"}
    enrolled(monkeypatch, fake, "withdraw")
    assert (fake.runners, fake.secrets, fake.tokens) == ([], {}, [])


def test_enrollment_requests_are_strict(monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "action": "enroll",
                    "alias": "demo",
                    "operation": "op",
                    "instance": "x",
                    "port": 3000,
                }
            )
        ),
    )
    with pytest.raises(ValueError, match="instance"):
        runner_enroll.main()
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps({"action": "enroll", "token": "x"}))
    )
    with pytest.raises(ValueError, match="Invalid"):
        runner_enroll.main()


def test_enrollment_rejects_a_repository_that_is_not_opted_in(monkeypatch):
    monkeypatch.setattr(
        forge,
        "admission",
        lambda api, alias, op, importing: forge.Repository(
            api, alias, op, actions=False
        ),
    )
    with pytest.raises(RuntimeError, match="not opted in"):
        runner_enroll.repository(cast(Any, FakeForge()), "demo", "op")


def test_runner_create_refuses_without_kvm(monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    with pytest.raises(RuntimeError, match="Runner VMs require an x86-64 Linux host"):
        runner_vm.create(cast(Any, object()), argparse.Namespace())
