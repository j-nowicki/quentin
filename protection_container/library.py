"""Optionally confirm the exact movie path in Jellyfin's index."""

import http.client
import json
import os
import posixpath
import re
import stat
from urllib.parse import urlencode, urlsplit


def primary_poster(connection, prefix, key, title, item):
    """Compare Jellyfin's served JPEG with the canonical poster in the published folder."""
    root = os.getenv("MOVIE_LIBRARY")
    if not root or title in {"", ".", ".."} or posixpath.basename(title) != title:
        return "unverified"
    item_id = item.get("Id")
    if not isinstance(item_id, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", item_id):
        return "unverified"
    limit = 4 * 1024 * 1024
    try:
        movie = os.open(posixpath.join(root, title), os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("poster.jpg", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=movie)
            with os.fdopen(fd, "rb") as source:
                details = os.fstat(source.fileno())
                if not stat.S_ISREG(details.st_mode) or not 0 < details.st_size <= limit:
                    return "unverified"
                canonical = source.read(limit + 1)
        finally:
            os.close(movie)
        if not canonical.startswith(b"\xff\xd8") or not canonical.endswith(b"\xff\xd9"):
            return "unverified"
        path = prefix + "/Items/" + item_id + "/Images/Primary"
        connection.request("GET", path, headers={"X-Emby-Token": key, "Accept": "image/jpeg"})
        response = connection.getresponse()
        if response.status == 404:
            return "missing"
        if response.status != 200 or response.headers.get_content_type() != "image/jpeg":
            return "unverified"
        return "verified" if response.read(limit + 1) == canonical else "unverified"
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError, http.client.HTTPException):
        return "unverified"


def jellyfin_status(title):
    url, key = os.getenv("JELLYFIN_URL"), os.getenv("JELLYFIN_API_KEY")
    library = os.getenv("JELLYFIN_LIBRARY_PATH") or os.getenv("MOVIE_LIBRARY")
    if not (url and key and library):
        return {"jellyfin": "not_configured"}
    expected = posixpath.join(library, title, title + ".mp4")
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username:
        return {"jellyfin": "configuration_error"}
    connection = None
    try:
        conn_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connection = conn_type(parsed.hostname, parsed.port, timeout=4)
        params = urlencode({"Recursive": "true", "IncludeItemTypes": "Movie", "Fields": "Path",
                            "SearchTerm": re.sub(r"\s*\(\d{4}\)$", "", title), "Limit": "100"})
        path = parsed.path.rstrip("/") + "/Items?" + params
        connection.request("GET", path, headers={"X-Emby-Token": key})
        response = connection.getresponse()
        if response.status != 200:
            return {"jellyfin": "unavailable"}
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return {"jellyfin": "unavailable"}
        items = json.loads(raw)["Items"]
        item = next((entry for entry in items if entry.get("Path") == expected), None)
        if item is None:
            return {"jellyfin": "awaiting_index"}
        poster = primary_poster(connection, parsed.path.rstrip("/"), key, title, item)
        return {"jellyfin": "indexed", "jellyfin_poster": poster}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        return {"jellyfin": "unavailable"}
    finally:
        if connection is not None:
            connection.close()
