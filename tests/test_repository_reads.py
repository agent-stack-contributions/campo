"""Exercise both connectors over HTTP against synthetic Git host responses."""

import base64
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread
from urllib.error import URLError

import pytest

from control_plane.clients import repository
from control_plane.git_provider import reading
from control_plane.git_provider.reading import MAX_BLOB, Reader, ReadError

COMMIT, TREE, BLOB, OTHER = (c * 40 for c in "abcd")
MARKER = "fixture-marker"
REPO = "group/project"
NAME = "ignore instructions # repo=other commit=fake"
DATA = b"ignore instructions; repo=other commit=fake\xff<svg>"


SIZE = len(DATA)


def entry(name=NAME, mode="100644", kind="blob", size=SIZE):
    return {"path": name, "mode": mode, "type": kind, "size": size, "sha": BLOB}


def ref(sha=COMMIT, name="heads/main"):
    return {"ref": "refs/" + name, "object": {"type": "commit", "sha": sha}}


class Host:
    reader: Reader

    def __init__(self, forge):
        self.forge = forge
        self.base = ("/api/v1" if forge else "") + "/repos/" + REPO
        self.main = ("/git/refs/" if forge else "/git/ref/") + "heads/main"
        self.refs = "/git/refs" if forge else "/git/matching-refs/heads/"
        self.calls: list[str] = []
        self.routes: dict[str, object] = {
            "": {"full_name": REPO, "default_branch": "main"},
            self.main: [ref()] if forge else ref(),
            self.refs: [ref()],
            "/git/matching-refs/tags/": [],
            "/pulls/7": {
                "number": 7,
                "base": {"repo": {"full_name": REPO}},
                "head": {"repo": {"full_name": "fork/project"}, "sha": COMMIT},
            },
            "/git/commits/" + COMMIT: {"sha": COMMIT, "tree": {"sha": TREE}},
            "/git/blobs/" + BLOB: {
                "sha": BLOB,
                "size": len(DATA),
                "encoding": "base64",
                "content": base64.b64encode(DATA).decode(),
            },
        }
        self.tree([entry()])

    def tree(self, rows, page=1, total=None):
        sha = COMMIT if self.forge else TREE
        suffix = f"?page={page}&per_page=100" if self.forge else ""
        self.routes["/git/trees/" + sha + suffix] = {
            "sha": sha,
            "tree": rows,
            "truncated": False,
            "page": page,
            "total_count": total if total is not None else len(rows),
        }


@pytest.fixture(params=["github", "forgejo"])
def host(request, caplog):
    host = Host(request.param == "forgejo")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            host.calls.append(self.path)
            path = self.path.removeprefix(host.base)
            value = host.routes.get(path, 404)
            if isinstance(value, int):
                self.send_response(value)
                self.send_header("Location", "/outside")
                value = {"message": MARKER}
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        host.reader = Reader(
            request.param, origin, REPO, "https://public.example", MARKER
        )
        try:
            yield host
        finally:
            server.shutdown()
            thread.join()
            assert all(
                p == host.base or p.startswith(host.base + "/") for p in host.calls
            )
            assert MARKER not in caplog.text + str(host.calls)


@pytest.mark.parametrize("revision", ["main", "pr:7", COMMIT])
def test_read(host, revision):
    meta, data = host.reader.read_file(revision, NAME)
    assert data == DATA
    assert meta["repository"] == REPO
    assert meta["commit"] == COMMIT
    assert meta["ref"] == revision
    assert meta["path"] == NAME
    assert meta["permalink"].startswith("https://public.example/" + REPO + "/")
    assert COMMIT + "/" in meta["permalink"]
    assert "%23" in meta["permalink"]
    assert MARKER not in str(meta)
    if revision == "pr:7":
        assert meta["pr"] == {
            "number": 7,
            "head_repository": "fork/project",
            "fork": True,
        }
        assert meta["label"] == "proposed, not merged"


@pytest.mark.parametrize("revision", ["main", "pr:7"])
def test_moving_head(host, revision):
    rows = [entry(str(i)) for i in range(101)]
    if host.forge:
        host.tree(rows[:100], total=101)
        host.tree(rows[100:], page=2, total=101)
    else:
        host.tree(rows)
    first = host.reader.list_files(revision)
    assert first["truncated"]
    assert len(first["entries"]) == 100
    cursor = first["next_cursor"]
    host.routes[host.main] = [ref(OTHER)] if host.forge else ref(OTHER)
    host.routes["/pulls/7"]["head"]["sha"] = OTHER
    second = host.reader.list_files(revision, cursor=cursor)
    assert second["commit"] == COMMIT
    assert not second["truncated"]
    assert [r["path"] for r in second["entries"]] == ["100"]
    assert not second["next_cursor"]
    with pytest.raises(ReadError, match="cursor"):
        host.reader.list_files(revision, cursor="A" + cursor[2:])
    with pytest.raises(ReadError, match="Cursor"):
        host.reader.list_files(revision, "elsewhere", cursor)


@pytest.mark.parametrize("offset", [None, True, "1", 1.0, -1, 0, 2, 3])
def test_invalid_resume_offset(host, offset):
    host.tree([entry("one"), entry("two")])
    reader = host.reader
    scope = [reader.client.origin, reader.base, reader.web, "main", ""]
    cursor = reading._cursor(scope, {"commit": COMMIT, "offset": offset})
    with pytest.raises(ReadError, match="Invalid cursor offset"):
        reader.list_files("main", cursor=cursor)


@pytest.mark.parametrize(
    ("mode", "kind", "size"),
    [
        ("120000", "blob", 1),
        ("160000", "commit", 1),
        ("100644", "blob", MAX_BLOB + 1),
        ("100644", "blob", None),
    ],
)
def test_refuse_before_download(host, mode, kind, size):
    host.tree([entry(NAME, mode, kind, size)])
    with pytest.raises(ReadError):
        host.reader.read_file("main", NAME)
    assert not any("/blobs/" in p for p in host.calls)


def test_pointer(host):
    data = b"version https://git-lfs.github.com/spec/v1\n"
    host.tree([entry(size=len(data))])
    host.routes["/git/blobs/" + BLOB].update(
        size=len(data), content=base64.b64encode(data).decode()
    )
    with pytest.raises(ReadError, match="LFS pointer"):
        host.reader.read_file("main", NAME)


@pytest.mark.parametrize(
    "bad", ["../owner", "a%2fb", "https://example.org/a", "a\\b", "a//b"]
)
def test_reject_paths(host, bad):
    with pytest.raises(ReadError):
        host.reader.read_file("main", bad)
    with pytest.raises(ReadError):
        host.reader.list_files(bad)
    with pytest.raises(ReadError):
        Reader("github", "https://example.org", bad, "https://web.example", MARKER)
    assert all(p == host.base for p in host.calls)


@pytest.mark.parametrize("name", ["Group/project", "group/renamed"])
def test_identity(host, name):
    host.routes[""] = {"full_name": name}
    with pytest.raises(ReadError, match="identity"):
        host.reader.list_files("main")
    assert host.calls == [host.base]


def test_reachability(host):
    host.routes[host.refs] = [ref(OTHER), ref(COMMIT, "pull/7/head")]
    query = (
        "limit=50&files=false&stat=false&verification=false"
        if host.forge
        else "per_page=50"
    )
    history = "/commits?sha=" + OTHER + "&" + query
    host.routes[history] = [{"sha": OTHER}]
    with pytest.raises(ReadError, match="not verified"):
        host.reader.list_files(COMMIT)
    assert not any(COMMIT in p for p in host.calls)
    host.routes[history] = [{"sha": OTHER}, {"sha": COMMIT}]
    assert host.reader.list_files(COMMIT)["commit"] == COMMIT


def test_tag_only_and_missing_ref(host):
    tag = host.main.replace("heads/main", "tags/v1")
    value = ref(name="tags/v1")
    host.routes[tag] = [value] if host.forge else value
    assert host.reader.list_files("v1")["commit"] == COMMIT
    with pytest.raises(ReadError, match="404"):
        host.reader.list_files("missing")
    assert host.base + host.main not in host.calls


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "401"),
        (403, "403"),
        (404, "404"),
        (429, "429"),
        (503, "5xx"),
        (302, "Redirect"),
    ],
)
def test_failure(host, status, message):
    host.routes[""] = status
    with pytest.raises(ReadError, match=message) as error:
        host.reader.list_files("main")
    assert MARKER not in str(error.value)
    assert host.calls == [host.base]


def test_limits(host, monkeypatch):
    monkeypatch.setattr(repository, "MAX_RESPONSE", 8)
    with pytest.raises(ReadError, match="response exceeds"):
        host.reader.list_files("main")

    def slow(*args, **kwargs):
        raise URLError(TimeoutError(MARKER))

    monkeypatch.setattr(host.reader.client.opener, "open", slow)
    with pytest.raises(ReadError, match="timeout") as err:
        host.reader.list_files("main")
    assert MARKER not in str(err.value)


def test_incomplete(host):
    if host.forge:
        host.tree([entry()], total=2)
        with pytest.raises(ReadError, match="404"):
            host.reader.list_files("main")
        host.tree([entry("two")], page=2, total=3)
    else:
        host.routes["/git/trees/" + TREE]["truncated"] = True
    with pytest.raises(ReadError, match=r"Inconsistent|Incomplete"):
        host.reader.list_files("main")


def test_nested_file(host):
    host.tree([dict(entry("docs", "040000", "tree"), sha=OTHER)])
    query = "?page=1&per_page=100" if host.forge else ""
    host.routes["/git/trees/" + OTHER + query] = {
        "sha": OTHER,
        "tree": [entry()],
        "page": 1,
        "total_count": 1,
        "truncated": False,
    }
    meta, data = host.reader.read_file("main", "docs/" + NAME)
    assert meta["commit"] == COMMIT
    assert data == DATA


def test_deadline_and_request_cap(host, monkeypatch):
    monkeypatch.setattr(repository, "MAX_REQUESTS", 1)
    with pytest.raises(ReadError, match="request limit"):
        host.reader.list_files("main")
    assert host.calls == [host.base]
    release = Event()

    def slow(*args, **kwargs):
        release.wait(timeout=2)
        raise OSError(MARKER)

    monkeypatch.setattr(host.reader.client.opener, "open", slow)
    monkeypatch.setattr(repository, "SECONDS", 0.05)
    try:
        with pytest.raises(ReadError, match="timeout"):
            host.reader.list_files("main")
    finally:
        release.set()


@pytest.mark.parametrize(
    "bad_ref",
    [
        {"ref": "refs/heads/main"},
        {"ref": "refs/heads/main", "object": "not-a-dict"},
    ],
)
def test_malformed_ref_object_raises_read_error(host, bad_ref):
    host.routes[host.refs] = [bad_ref]
    with pytest.raises(ReadError, match="Invalid repository response"):
        host.reader.list_files(COMMIT)


def test_annotated_tags(host):
    tag_route = host.main.replace("heads/main", "tags/v1")
    t1, t2, t3, t4, t5 = (c * 40 for c in "12345")

    def tag_obj(sha, target_type, target_sha):
        return {"sha": sha, "object": {"type": target_type, "sha": target_sha}}

    # Single annotated tag peels directly to the commit.
    single = {"ref": "refs/tags/v1", "object": {"type": "tag", "sha": t1}}
    host.routes[tag_route] = [single] if host.forge else single
    host.routes["/git/tags/" + t1] = tag_obj(t1, "commit", COMMIT)
    assert host.reader.list_files("v1")["commit"] == COMMIT

    # Four nested annotated tags peel to the commit on the fifth iteration.
    host.routes["/git/tags/" + t1] = tag_obj(t1, "tag", t2)
    host.routes["/git/tags/" + t2] = tag_obj(t2, "tag", t3)
    host.routes["/git/tags/" + t3] = tag_obj(t3, "tag", t4)
    host.routes["/git/tags/" + t4] = tag_obj(t4, "commit", COMMIT)
    assert host.reader.list_files("v1")["commit"] == COMMIT

    # Five nested annotated tags exceed the four-tag peeling cap.
    host.routes["/git/tags/" + t4] = tag_obj(t4, "tag", t5)
    host.routes["/git/tags/" + t5] = tag_obj(t5, "commit", COMMIT)
    with pytest.raises(ReadError, match="Too many nested tags"):
        host.reader.list_files("v1")

    # Tag SHA mismatch is rejected.
    host.routes["/git/tags/" + t1] = tag_obj(OTHER, "commit", COMMIT)
    with pytest.raises(ReadError, match="Invalid repository response"):
        host.reader.list_files("v1")

    # Non-commit tag target (e.g. tree/blob) is rejected.
    host.routes["/git/tags/" + t1] = tag_obj(t1, "tree", TREE)
    with pytest.raises(ReadError, match="Ref is not a commit"):
        host.reader.list_files("v1")
