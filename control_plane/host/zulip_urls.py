"""Check addresses shared by Zulip and discussion settings."""

from urllib.parse import urlsplit


def parse_http_url(raw: str, label: str) -> str:
    """Check the host and port before the doctor builds a request."""
    cleaned = raw.rstrip("/")
    if not cleaned.startswith(("http://", "https://")):
        raise ValueError(f"{label} must start with http:// or https://")
    try:
        parsed = urlsplit(cleaned)
        # Reading port also checks its syntax and range.
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} has an invalid host or port") from exc
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} must not contain credentials")
    if not parsed.hostname:
        raise ValueError(f"{label} requires a hostname")
    # Even an empty query or fragment would hide the appended endpoint.
    if "?" in cleaned or "#" in cleaned:
        raise ValueError(f"{label} must not contain a query or fragment")
    if not parsed.path.isascii():
        raise ValueError(f"{label} must use percent encoding for non-ASCII paths")
    return cleaned
