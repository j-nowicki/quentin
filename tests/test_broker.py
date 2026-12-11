import http.client
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from protection_container.broker import listener
from protection_container.queue import Queue


class Connection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "run" / "submit.sock"
        self.jobs = Queue(Path(tmp.name) / "state")
        ctx = listener(self.path, self.jobs)
        server = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def call(self, method, path, owner, body=None):
        conn = Connection(self.path)
        try:
            conn.request(method, path, json.dumps(body) if body else None, headers={
                "Content-Type": "application/json", "X-Quentin-Requester": owner,
            })
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_owner_receipt_and_private_history(self):
        info_hash = "b" * 40
        job = {"title": "Open Movie (2020)", "magnet": "magnet:?xt=urn:btih:" + info_hash}
        code, result = self.call("POST", "/submit", "telegram:1", job)
        self.assertEqual((code, result), (202, {"state": "queued", "id": info_hash}))
        url = "/status/" + info_hash
        self.assertEqual(self.call("GET", url, "telegram:1")[0], 200)
        self.assertEqual(self.call("GET", url, "telegram:2")[0], 404)
        self.assertEqual(self.call("GET", "/jobs", "telegram:2"), (200, {"jobs": []}))
        self.assertEqual(self.call("GET", "/jobs", "telegram:1")[1]["jobs"][0]["id"], info_hash)
        self.assertEqual(self.call("GET", url, "operator")[0], 403)
        self.assertEqual(self.call("POST", "/retry", "telegram:1", job)[0], 404)
        job["requester"] = "telegram:1"
        self.assertEqual(self.call("POST", "/submit", "telegram:2", job)[0], 400)

    def test_optional_artwork_is_restricted_at_intake(self):
        data = {"title": "Open Movie", "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
                "poster_url": "https://example.org/poster.jpg"}
        self.assertEqual(self.call("POST", "/submit", "slack:U23", data)[0], 400)


if __name__ == "__main__":
    unittest.main()
