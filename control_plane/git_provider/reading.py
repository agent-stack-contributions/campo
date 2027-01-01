"""Read tracked objects at a verified revision, independently of review permissions."""

import base64
import hmac
import json
import re
import secrets
from typing import Any, Protocol
from urllib.parse import quote

from control_plane.clients.http import JsonClient
from control_plane.clients.repository import (
    Missing,
    RepositoryGet,
)
from control_plane.clients.repository import ReadError as ReadError
from control_plane.git_provider.protocol import Row

# Couples to repository.MAX_RESPONSE (6 MiB): a 4 MiB blob expands to ~5.33 MiB
# in base64 plus JSON/newlines. Raising MAX_BLOB requires raising MAX_RESPONSE.
MAX_BLOB = 4 * 1024 * 1024
# At PAGE = 100, listing a MAX_ENTRIES directory takes at most 20 Forgejo tree
# requests, leaving headroom inside repository.MAX_REQUESTS (40) for metadata,
# ref peeling, and nested path traversal.
MAX_ENTRIES = 2000
PAGE = 100
_SHA = re.compile(r"[0-9a-f]{40}")
_CURSOR_KEY = secrets.token_bytes(32)


class RepositoryReader(Protocol):
    """Optional capability, not a requirement for registered Git providers."""

    def list_files(self, ref: str, path: str = "", cursor: str = "") -> Row: ...
    def read_file(self, ref: str, path: str) -> tuple[Row, bytes]: ...


def _check(ok: bool, message: str = "Invalid repository response") -> None:
    if not ok:
        raise ReadError(message)


def _row(value: Any) -> Row:
    if not isinstance(value, dict):
        raise ReadError("Invalid repository response")
    return value


def _sha(value: Any) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ReadError("Invalid object ID")
    return value


def _repository(name: Any) -> str:
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[\w-][\w.-]*/[\w.-]+", name, re.ASCII)
        or name.split("/")[1] in (".", "..")
    ):
        raise ReadError("Invalid repository name")
    return name


def _parts(path: str) -> list[str]:
    _check(
        isinstance(path, str)
        and len(path) <= 1024
        and not re.search(r"[%\\\x00-\x1f\x7f\ud800-\udfff]", path),
        "Invalid path",
    )
    parts = path.split("/") if path else []
    _check(len(parts) <= 16 and not {"", ".", ".."}.intersection(parts), "Invalid path")
    return parts


def _entry(item: Row) -> Row:
    name = item.get("path")
    _check(isinstance(name, str) and len(_parts(name)) == 1)
    mode = item.get("mode")
    kind = {
        "040000": "tree",
        "100644": "blob",
        "100755": "blob",
        "120000": "symlink",
        "160000": "submodule",
    }.get(str(mode))
    _check(
        kind is not None
        and item.get("type")
        == {"symlink": "blob", "submodule": "commit"}.get(str(kind), kind)
    )
    size = item.get("size")
    if kind == "blob":
        _check(type(size) is int and size >= 0, "Missing file size")
    return {
        "path": name,
        "sha": _sha(item.get("sha")),
        "type": kind,
        "size": size if kind == "blob" else None,
    }


def _add(entries: Row, rows: Any) -> None:
    _check(
        isinstance(rows, list) and len(entries) + len(rows) <= MAX_ENTRIES,
        "Invalid or oversized directory",
    )
    for raw in rows:
        entry = _entry(_row(raw))
        _check(entry["path"] not in entries, "Duplicate tree entry")
        entries[entry["path"]] = entry


def _tree(api: RepositoryGet, sha: str, forge: bool) -> Row:
    entries: Row = {}
    total = None
    for page in range(1, MAX_ENTRIES + 1):
        query = f"?page={page}&per_page={PAGE}" if forge else ""
        response = _row(api.get(f"/git/trees/{sha}{query}"))
        _check(response.get("sha") == sha, "Tree identity mismatch")
        _add(entries, response.get("tree"))
        if not forge:
            _check(response.get("truncated") is False, "Incomplete GitHub tree")
            return entries
        # Forgejo can report truncated=false before the final page.
        count = response.get("total_count")
        _check(
            type(count) is int
            and len(entries) <= count <= MAX_ENTRIES
            and total in (None, count)
            and response.get("page") == page,
            "Inconsistent Forgejo tree count or page",
        )
        total = count
        if len(entries) == total:
            return entries
        _check(bool(response["tree"]), "Incomplete Forgejo tree")
    raise ReadError("Tree page limit reached")


def _blob(api: RepositoryGet, entry: Row) -> bytes:
    _check(
        entry["type"] == "blob", "Not a regular file; links and submodules are refused"
    )
    _check(entry["size"] <= MAX_BLOB, "File exceeds limit")
    response = _row(api.get("/git/blobs/" + entry["sha"]))
    content = response.get("content")
    if not isinstance(content, str):
        raise ReadError("Missing blob content")
    _check(
        response.get("sha") == entry["sha"]
        and response.get("size") == entry["size"]
        and response.get("encoding") == "base64"
    )
    try:
        data = base64.b64decode("".join(content.splitlines()), validate=True)
    except ValueError:
        raise ReadError("Invalid blob encoding") from None
    _check(len(data) == entry["size"], "Blob size mismatch")
    _check(
        not data.startswith(
            (
                b"version https://git-lfs.github.com/spec/",
                b"version https://hawser.github.com/spec/",
            )
        ),
        "Git LFS pointer; file not stored in Git",
    )
    return data


def _cursor(scope: list[str], state: Row) -> str:
    data = json.dumps([scope, state]).encode()
    return base64.urlsafe_b64encode(
        hmac.digest(_CURSOR_KEY, data, "sha256") + data
    ).decode()


def _resume(scope: list[str], cursor: str) -> Row:
    _check(isinstance(cursor, str) and len(cursor) <= 65536, "Invalid cursor")
    try:
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
    except ValueError:
        raise ReadError("Invalid cursor") from None
    data = raw[32:]
    _check(
        hmac.compare_digest(raw[:32], hmac.digest(_CURSOR_KEY, data, "sha256")),
        "Invalid cursor",
    )
    original, state = json.loads(data)
    _check(scope == original, "Cursor belongs to another request")
    return _row(state)


class Reader:
    def __init__(
        self, provider: str, origin: str, repository: str, web: str, token: str
    ) -> None:
        _check(
            provider in ("github", "forgejo") and bool(token),
            "Repository access not configured",
        )
        self.forge = provider == "forgejo"
        self.repository = _repository(repository)
        self.web = web.rstrip("/")
        self.base = ("/api/v1" if self.forge else "") + "/repos/" + repository
        try:
            self.client = JsonClient(
                origin,
                auth_header=("token " if self.forge else "Bearer ") + token,
                headers={"Accept": "application/json"},
            )
        except ValueError:
            raise ReadError("Invalid repository origin") from None

    def _pull(self, api: RepositoryGet, number: int) -> Row:
        pull = _row(api.get(f"/pulls/{number}"))
        base = _row(_row(pull.get("base")).get("repo"))
        _check(
            pull.get("number") == number and base.get("full_name") == self.repository,
            "Pull request identity mismatch",
        )
        head = _row(pull.get("head"))
        name = _repository(_row(head.get("repo")).get("full_name"))
        return {
            "commit": _sha(head.get("sha")),
            "pr": {
                "number": number,
                "head_repository": name,
                "fork": name != self.repository,
            },
            "label": "proposed, not merged",
        }

    def _peel(self, api: RepositoryGet, obj: Row) -> str:
        for _ in range(5):
            sha = _sha(obj.get("sha"))
            if obj.get("type") == "commit":
                return sha
            _check(obj.get("type") == "tag", "Ref is not a commit")
            tag = _row(api.get("/git/tags/" + sha))
            _check(tag.get("sha") == sha)
            obj = _row(tag.get("object"))
        raise ReadError("Too many nested tags")

    def _named(self, api: RepositoryGet, ref: str) -> str:
        for namespace in ("heads", "tags"):
            name = namespace + "/" + ref
            try:
                rows = api.get(
                    ("/git/refs/" if self.forge else "/git/ref/") + quote(name)
                )
            except Missing:
                if namespace == "tags":
                    raise
                continue
            if not self.forge:
                rows = [rows]
            _check(isinstance(rows, list))
            for row in rows:
                if _row(row).get("ref") == "refs/" + name:
                    return self._peel(api, _row(row.get("object")))
        raise ReadError("Unresolved repository ref")

    def _verify(self, api: RepositoryGet, sha: str, default: Any) -> None:
        # A commit lookup alone can see objects shared with forks. Accept only
        # positive branch or tag evidence, not the mere existence of an object.
        paths = (
            ["/git/refs"]
            if self.forge
            else ["/git/matching-refs/heads/", "/git/matching-refs/tags/"]
        )
        tip = None
        for path in paths:
            rows = api.get(path)
            _check(isinstance(rows, list))
            for row in rows:
                name = _row(row).get("ref")
                if isinstance(name, str) and name.startswith(
                    ("refs/heads/", "refs/tags/")
                ):
                    obj = _row(_row(row).get("object"))
                    if obj.get("type") == "commit":
                        if obj.get("sha") == sha:
                            return
                        if name == f"refs/heads/{default}":
                            tip = _sha(obj.get("sha"))
        if tip:
            # Search only from a listed tip, never from the supplied object.
            # A 50-commit window covers recent branch work in one request;
            # Forgejo disables files/stat/verification payloads so that single
            # response stays well under repository.MAX_RESPONSE.
            limit = (
                "limit=50&files=false&stat=false&verification=false"
                if self.forge
                else "per_page=50"
            )
            history = api.get(f"/commits?sha={tip}&{limit}")
            _check(isinstance(history, list))
            if any(_row(commit).get("sha") == sha for commit in history):
                return
        raise ReadError(
            "Commit not verified at a branch or tag; use a named ref or pr:N"
        )

    def _resolve(self, api: RepositoryGet, ref: str, default: Any) -> Row:
        _check(bool(_parts(ref)), "Missing ref")
        if re.fullmatch("pr:[1-9][0-9]{0,15}", ref):
            return self._pull(api, int(ref[3:]))
        _check(not re.search(r"[:~^?*\[ ]|\.\.|@\{", ref), "Invalid ref")
        if _SHA.fullmatch(ref.lower()):
            sha = ref.lower()
            self._verify(api, sha, default)
        else:
            sha = self._named(api, ref)
        return {
            "commit": sha,
            "label": "stored baseline, not a fresh render or live screen",
        }

    def _walk(
        self, ref: str, path: str, cursor: str, file: bool
    ) -> tuple[RepositoryGet, Row, Row]:
        parts = _parts(path)
        _check(not file or bool(parts), "Missing file path")
        api = RepositoryGet(self.client, self.base)
        repo = _row(api.get())
        _check(
            repo.get("full_name") == self.repository,
            "Repository identity mismatch",
        )
        scope = [self.client.origin, self.base, self.web, ref, path]
        state = (
            _resume(scope, cursor)
            if cursor
            else self._resolve(api, ref, repo.get("default_branch"))
        )
        commit = state["commit"]
        sha = commit
        # GitHub's /git/trees endpoint requires a tree SHA (fetched via
        # /git/commits), whereas Forgejo accepts the commit SHA directly.
        if not self.forge:
            obj = _row(api.get("/git/commits/" + commit))
            _check(obj.get("sha") == commit, "Commit identity mismatch")
            sha = _sha(_row(obj.get("tree")).get("sha"))
        entries = _tree(api, sha, self.forge)
        for part in parts[:-1] if file else parts:
            _check(
                part in entries and entries[part]["type"] == "tree",
                "Not a directory; links and submodules are refused",
            )
            entries = _tree(api, entries[part]["sha"], self.forge)
        route = "src/commit" if self.forge else ("blob" if file else "tree")
        url = f"{self.web}/{self.repository}/{route}/{commit}" + (
            "/" + quote(path) if path else ""
        )
        meta = dict(
            state, repository=self.repository, ref=ref, path=path, permalink=url
        )
        if file:
            _check(parts[-1] in entries, "Path absent at this commit")
            return api, meta, entries[parts[-1]]
        start = meta.pop("offset", None) if cursor else 0
        if type(start) is not int or (cursor and not 0 < start < len(entries)):
            raise ReadError("Invalid cursor offset")
        end = start + PAGE
        more = end < len(entries)
        meta.update(
            entries=list(entries.values())[start:end],
            truncated=more,
            next_cursor=_cursor(scope, dict(state, offset=end)) if more else "",
        )
        return api, meta, {}

    def list_files(self, ref: str, path: str = "", cursor: str = "") -> Row:
        return self._walk(ref, path, cursor, False)[1]

    def read_file(self, ref: str, path: str) -> tuple[Row, bytes]:
        api, meta, entry = self._walk(ref, path, "", True)
        return meta, _blob(api, entry)
