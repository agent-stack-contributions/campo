"""The service name api is not an API path segment."""

import urllib.request

import pytest

from control_plane.clients.paperclip import PaperclipClient, paperclip_from_env
from qualification.data_science import probes


@pytest.mark.parametrize("url", ["http://api/", "http://api/api/"])
def test_paperclip_preserves_api_hostname(monkeypatch, url):
    monkeypatch.setenv("PAPERCLIP_API_URL", url)
    monkeypatch.setenv("PAPERCLIP_API_KEY", "sample")
    monkeypatch.delenv("PAPERCLIP_OWNER_EMAIL", raising=False)
    monkeypatch.setattr(
        PaperclipClient, "call", lambda self, path, *_: self.origin + path
    )
    assert paperclip_from_env()("/api/issues/CAM-1") == "http://api/api/issues/CAM-1"


@pytest.mark.parametrize("url", ["http://api/", "http://api/api/"])
def test_comment_preserves_api_hostname(monkeypatch, url):
    seen = []

    def capture(self, request, **kwargs):
        seen.append(request.full_url)
        raise OSError("no network")

    monkeypatch.delenv("PAPERCLIP_RUN_ID", raising=False)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", capture)
    probes.comment({"PAPERCLIP_API_URL": url, "PAPERCLIP_API_KEY": "sample"}, "CAM-1")
    assert seen == ["http://api/api/issues/CAM-1/comments"]
