"""Execute native policy, real Git refusals and native queued fast-forward merge."""

import base64
import hashlib
import json
import subprocess
import tarfile
import time

from .native import command
from .tokens import scope_delivery_tokens

ROUTE = "/repos/sample-studio/example-project"
FORK = "/repos/fixture-author/proposal"
PYTHON_IMAGE = (
    "python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b"
)


def approve(forge, actor, number, head):
    status, review = forge.api(
        actor,
        "POST",
        ROUTE + f"/pulls/{number}/reviews",
        {
            "event": "APPROVED",
            "commit_id": head,
            "body": "Synthetic exact-revision review; not a production assessment.",
        },
    )
    assert status == 200, review
    forge.events.append({"reviewer": actor, "review": review})


def merge(forge, number, head, *, queued=False):
    for _ in range(90):
        _, current = forge.api("owner", "GET", ROUTE + f"/pulls/{number}")
        if current["mergeable"]:
            status, body = forge.api(
                "merger",
                "POST",
                ROUTE + f"/pulls/{number}/merge",
                {
                    "Do": "fast-forward-only",
                    "head_commit_id": head,
                    "merge_when_checks_succeed": queued,
                },
            )
            # Conflict checking can restart between GET and POST after a rebase.
            # Wait only for this native transient, never for a policy refusal.
            if status != 405 or body.get("message") != "Please try again later":
                return status, body
            forge.events.append(
                {
                    "case": "native-mergeability-changed-after-read",
                    "head": head,
                    "status": status,
                    "body": body,
                }
            )
        time.sleep(1)
    raise AssertionError(
        {"reason": "native mergeability did not settle", "pr": current}
    )


def held(forge, label, number, head):
    status, body = merge(forge, number, head)
    forge.events.append({"case": label, "status": status, "body": body})
    assert status in {405, 409}, (label, status, body)
    assert "Please try again later" not in body.get("message", ""), body
    assert not forge.api("owner", "GET", ROUTE + f"/pulls/{number}")[1]["merged"]


def set_status(forge, head, state, *, actor="merger", route=ROUTE):
    for _ in range(90):
        status, _ = forge.api("owner", "GET", route + "/git/commits/" + head)
        if status == 200:
            break
        assert status == 404
        time.sleep(1)
    else:
        raise AssertionError(
            "Forgejo did not fetch the proposed commit into the target repository"
        )
    status, value = forge.api(
        actor,
        "POST",
        route + "/statuses/" + head,
        {"state": state, "context": "qualification/tests"},
    )
    assert status == 201, value


def change(forge, value, *, branch="main", name="value.py"):
    status, previous = forge.api(
        "author", "GET", FORK + "/contents/" + name + "?ref=" + branch
    )
    body = {
        "branch": branch,
        "message": "Synthetic change",
        "content": base64.b64encode(value.encode()).decode(),
    }
    if status == 200:
        body["sha"] = previous["sha"]
    status, result = forge.api(
        "author", "PUT" if "sha" in body else "POST", FORK + "/contents/" + name, body
    )
    assert status in {200, 201}, result
    return result["commit"]["sha"]


def execute(forge, head, *, expected):
    """Only exported source reaches candidate execution; no Git or service tokens."""
    repository = forge.root / "export-source.git"
    if not repository.exists():
        forge.git(
            "author",
            "clone",
            "--bare",
            forge.origin + "/fixture-author/proposal.git",
            str(repository),
        )
    forge.git("author", "fetch", "origin", head, cwd=repository)
    tree = forge.git(
        "author", "rev-parse", "FETCH_HEAD^{tree}", cwd=repository
    ).stdout.strip()
    archive = forge.root / (head + ".tar")
    forge.git(
        "author",
        "archive",
        "--format=tar",
        "--output=" + str(archive),
        "FETCH_HEAD",
        cwd=repository,
    )
    export = forge.root / ("export-" + head)
    export.mkdir(mode=0o755)
    with tarfile.open(archive) as source:
        source.extractall(export, filter="data")
    result = subprocess.run(  # noqa: S603 -- fixed fixture command with synthetic exported source
        [  # noqa: S607 -- native Docker from qualification PATH
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "32",
            "--memory",
            "128m",
            "--cpus",
            "1",
            "-v",
            f"{export}:/candidate:ro",
            PYTHON_IMAGE,
            "python",
            "-I",
            "-c",
            "import os,pathlib; "
            "assert not any('TOKEN' in k or 'PASSWORD' in k for k in os.environ); "
            "assert not pathlib.Path('/var/run/docker.sock').exists(); "
            "scope={}; exec(pathlib.Path('/candidate/value.py').read_text(),scope); "
            "assert scope['VALUE']==42, 'candidate-value-regression'",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    forge.events.append(
        {
            "case": "isolated-execution",
            "head": head,
            "tree": tree,
            "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "exit_code": result.returncode,
            "stderr": result.stderr,
            "network": "none",
            "credential_mounts": [],
        }
    )
    if expected:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1, result.stderr
        assert "candidate-value-regression" in result.stderr


def test_native_delivery(forge):
    forge.policy()
    assert "changed=0 " in forge.policy()
    status, protection = forge.api("owner", "GET", ROUTE + "/branch_protections/main")
    assert status == 200
    forge.events.append({"case": "policy-readback", "protection": protection})
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    scope_delivery_tokens(forge)
    head = change(forge, "VALUE = 0\n")
    status, pr = forge.api(
        "author",
        "POST",
        ROUTE + "/pulls",
        {
            "title": "Synthetic native delivery",
            "head": "fixture-author:main",
            "base": "main",
        },
    )
    assert status == 201, pr
    number = pr["number"]
    held(forge, "never-reported-check", number, head)
    set_status(forge, head, "success", actor="author", route=FORK)
    held(forge, "forged-fork-status", number, head)
    for actor in ("author", "reviewer", "verifier", "outsider"):
        status, body = forge.api(
            actor,
            "POST",
            ROUTE + "/statuses/" + head,
            {"state": "success", "context": "qualification/tests"},
        )
        forge.events.append(
            {
                "case": "canonical-status-denial",
                "actor": actor,
                "status": status,
                "body": body,
            }
        )
        assert status in {403, 404}
        assert forge.api(
            actor, "PATCH", ROUTE + "/branch_protections/main", {"enable_push": True}
        )[0] in {403, 404}
        assert forge.api(
            actor, "GET", "/repos/sample-studio/unrelated-project/contents"
        )[0] in {403, 404}
    approve(forge, "reviewer", number, head)
    approve(forge, "merger", number, head)
    execute(forge, head, expected=False)
    set_status(forge, head, "failure")
    held(forge, "failed-execution", number, head)
    set_status(forge, head, "success")
    held(forge, "writer-cannot-replace-verifier-approval", number, head)
    head = change(forge, "VALUE = 42\n")
    execute(forge, head, expected=True)
    set_status(forge, head, "success")
    approve(forge, "verifier", number, head)
    held(forge, "push-invalidates-old-review", number, head)
    _git_denials(forge, head)
    approve(forge, "reviewer", number, head)
    head = _advance_base(forge, number, head)
    _queue_and_restart(forge, number, head)


def _advance_base(forge, number, head):
    checkout = forge.root / "real-git"
    canonical = forge.origin + "/sample-studio/example-project.git"
    forge.git("author", "fetch", canonical, "main", cwd=checkout)
    forge.git("author", "checkout", "-b", "advance", "FETCH_HEAD", cwd=checkout)
    (checkout / "marker.txt").write_text("Separate legitimate change\n")
    forge.git("author", "add", "marker.txt", cwd=checkout)
    forge.git(
        "author",
        "-c",
        "user.name=Synthetic author",
        "-c",
        "user.email=author@example.org",
        "commit",
        "-m",
        "Advance target through native review",
        cwd=checkout,
    )
    forge.git("author", "diff", "--check", "HEAD^", "HEAD", cwd=checkout)
    forge.git("author", "push", "origin", "advance", cwd=checkout)
    advance = forge.git("author", "rev-parse", "HEAD", cwd=checkout).stdout.strip()
    status, pr = forge.api(
        "author",
        "POST",
        ROUTE + "/pulls",
        {
            "title": "Synthetic legitimate base update",
            "head": "fixture-author:advance",
            "base": "main",
        },
    )
    assert status == 201, pr
    approve(forge, "reviewer", pr["number"], advance)
    approve(forge, "verifier", pr["number"], advance)
    set_status(forge, advance, "success")
    assert merge(forge, pr["number"], advance)[0] in {200, 204}
    status, body = merge(forge, number, head)
    _, branch = forge.api("owner", "GET", ROUTE + "/branches/main")
    log = command(["docker", "logs", forge.name])
    forge.events.append(
        {
            "case": "stale-base-after-another-approved-merge",
            "status": status,
            "body": body,
            "main_before": advance,
            "main_after": branch["commit"]["id"],
            "server_log": log,
        }
    )
    assert status in {405, 409, 500}, body
    if status == 500:
        assert "Not possible to fast-forward" in log, log
    assert branch["commit"]["id"] == advance
    assert not forge.api("owner", "GET", ROUTE + f"/pulls/{number}")[1]["merged"]
    forge.git("author", "checkout", "main", cwd=checkout)
    forge.git("author", "fetch", canonical, "main", cwd=checkout)
    forge.git(
        "author",
        "-c",
        "user.name=Synthetic author",
        "-c",
        "user.email=author@example.org",
        "rebase",
        "FETCH_HEAD",
        cwd=checkout,
    )
    forge.git("author", "push", "--force-with-lease", "origin", "main", cwd=checkout)
    head = forge.git("author", "rev-parse", "HEAD", cwd=checkout).stdout.strip()
    held(forge, "rebase-requires-fresh-evidence", number, head)
    execute(forge, head, expected=True)
    set_status(forge, head, "success")
    approve(forge, "verifier", number, head)
    approve(forge, "reviewer", number, head)
    return head


def _git_denials(forge, head):
    checkout = forge.root / "real-git"
    forge.git(
        "author", "clone", forge.origin + "/fixture-author/proposal.git", str(checkout)
    )
    for actor in ("author", "reviewer", "verifier", "merger", "owner"):
        result = forge.git(
            actor,
            "push",
            "--no-verify",
            forge.origin + "/sample-studio/example-project.git",
            head + ":refs/heads/main",
            cwd=checkout,
            allow_failure=True,
        )
        forge.events.append(
            {
                "case": "real-git-direct-push",
                "actor": actor,
                "exit_code": result.returncode,
                "stderr": result.stderr,
            }
        )
        assert result.returncode != 0, actor


def _queue_and_restart(forge, number, head):
    status, body = merge(forge, number, "0" * 40)
    forge.events.append({"case": "wrong-exact-head", "status": status, "body": body})
    assert status == 409, body
    set_status(forge, head, "pending")
    status, body = merge(forge, number, head, queued=True)
    forge.events.append(
        {"case": "native-auto-merge-queued", "status": status, "body": body}
    )
    assert status == 201, body
    before = json.loads(command(["docker", "inspect", forge.name]))[0]
    command(["docker", "restart", forge.name])
    port = command(["docker", "port", forge.name, "3000/tcp"]).rsplit(":", 1)[1]
    forge.origin = "http://127.0.0.1:" + port
    forge.wait()
    after = json.loads(command(["docker", "inspect", forge.name]))[0]
    forge.events.append(
        {
            "case": "disposable-restart",
            "before_id": before["Id"],
            "after_id": after["Id"],
            "before_started": before["State"]["StartedAt"],
            "after_started": after["State"]["StartedAt"],
        }
    )
    held(forge, "restart-preserves-check-hold", number, head)
    set_status(forge, head, "success")
    for _ in range(60):
        _, pr = forge.api("owner", "GET", ROUTE + f"/pulls/{number}")
        if pr["merged"]:
            break
        time.sleep(1)
    assert pr["merged"], pr
    _, branch = forge.api("owner", "GET", ROUTE + "/branches/main")
    checkout = forge.root / "real-git"
    forge.git(
        "author",
        "fetch",
        forge.origin + "/sample-studio/example-project.git",
        "main",
        cwd=checkout,
    )
    reviewed_tree = forge.git(
        "author", "rev-parse", head + "^{tree}", cwd=checkout
    ).stdout.strip()
    delivered_tree = forge.git(
        "author", "rev-parse", "FETCH_HEAD^{tree}", cwd=checkout
    ).stdout.strip()
    forge.events.append(
        {
            "case": "native-merged-readback",
            "reviewed_head": head,
            "main": branch["commit"]["id"],
            "reviewed_tree": reviewed_tree,
            "delivered_tree": delivered_tree,
            "merged_by": pr["merged_by"]["login"],
        }
    )
    assert branch["commit"]["id"] == head
    assert delivered_tree == reviewed_tree
