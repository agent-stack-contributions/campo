"""Paperclip API client: a bearer-authenticated JsonClient.

Paperclip lists aren't paged the way Forgejo's are, so this has no `paginate`.
"""

from typing import Any

from control_plane.clients.http import JsonClient


class PaperclipClient(JsonClient):
    def __init__(self, origin: str, token: str, **options: Any) -> None:
        super().__init__(origin, auth_header="Bearer " + token, **options)
