import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from protection_container.library import jellyfin_status


class LibraryStatusTests(unittest.TestCase):
    def test_title_match_requires_exact_path_and_poster_is_independent(self):
        title = "Example (2020)"
        item = {"Id": "a" * 32, "Path": f"/movies/{title}/{title}.mp4"}
        items = Mock(status=200)
        items.read.return_value = json.dumps({"Items": [item]}).encode()
        jpeg = b"\xff\xd8fake-image\xff\xd9"
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            "JELLYFIN_URL": "http://example.test", "JELLYFIN_API_KEY": "fixture",
            "JELLYFIN_LIBRARY_PATH": "/movies", "MOVIE_LIBRARY": work,
        }), patch("protection_container.library.http.client.HTTPConnection") as constructor:
            target = Path(work) / title
            target.mkdir()
            image = Mock(status=200)
            image.headers.get_content_type.return_value = "image/jpeg"
            connection = constructor.return_value
            connection.getresponse.return_value = items
            self.assertEqual(jellyfin_status(title), {"jellyfin": "indexed", "jellyfin_poster": "missing"})
            (target / "poster.jpg").write_bytes(jpeg)
            for content, expected in ((jpeg, "verified"), (b"different", "unverified")):
                image.read.return_value = content
                connection.getresponse.side_effect = [items, image]
                self.assertEqual(jellyfin_status(title), {"jellyfin": "indexed", "jellyfin_poster": expected})
            os.environ["JELLYFIN_LIBRARY_PATH"] = "/wrong"
            connection.getresponse.side_effect = [items]
            self.assertEqual(jellyfin_status(title), {"jellyfin": "awaiting_index"})
