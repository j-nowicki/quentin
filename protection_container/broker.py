"""Submit movies and read a requester's receipts on an operator-owned socket."""

import argparse
import contextlib
import fcntl
import json
import logging
import os
import re
from pathlib import Path
import socketserver
import stat
from http.server import BaseHTTPRequestHandler


LOG = logging.getLogger(__name__)
MAX_REQUEST = 8192
REQUESTER = re.compile(r"(?:slack:[A-Z0-9]{2,40}|telegram:[0-9]{1,24})")


def public_job(job):
    fields = ("id", "title", "state", "subtitles", "poster", "error_code")
    result = {key: job[key] for key in fields if key in job}
    if job["state"] == "failed":
        result["detail"] = job.get("detail") or "Processing failed"
    return result


class SubmitHandler(BaseHTTPRequestHandler):
    server_version = "Quentin"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def reply(self, status, payload):
        body = json.dumps(payload, ensure_ascii=True).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # A request line or user-supplied title can contain private viewing data.
        pass

    def requester(self):
        names = self.headers.get_all("X-Quentin-Requester", [])
        if len(names) == 1 and REQUESTER.fullmatch(names[0]):
            return names[0]
        self.reply(403, {"error": "requester required"})

    def do_GET(self):
        owner = self.requester()
        if not owner:
            return
        if self.path == "/jobs":
            jobs = self.server.jobs.for_requester(owner)
            return self.reply(200, {"jobs": [public_job(job) for job in jobs]})
        match = re.fullmatch(r"/status/([0-9a-f]{40})", self.path)
        if match:
            try:
                job = public_job(self.server.jobs.for_requester(owner, match[1]))
            except KeyError:
                pass
            else:
                if job["state"] == "published":
                    from .library import jellyfin_status
                    job.update(jellyfin_status(job["title"]))
                return self.reply(200, job)
        self.reply(404, {"error": "unknown job or operation"})

    def do_POST(self):
        if self.path != "/submit":
            return self.reply(404, {"error": "unknown operation"})
        owner = self.requester()
        if not owner:
            return
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "expected application/json"})
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
            return self.reply(400, {"error": "expected one fixed-length body"})
        try:
            length = int(lengths[0])
            if not 0 < length <= MAX_REQUEST:
                return self.reply(413, {"error": "invalid request size"})
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete request")
            data = json.loads(raw)
            if not isinstance(data, dict) or set(data) not in ({"title", "magnet"}, {"title", "magnet", "poster_url"}):
                raise ValueError("expected title and magnet")
            if not all(isinstance(value, str) for value in data.values()):
                raise ValueError("expected text fields")
            from .artwork import validate_url
            poster = validate_url(data["poster_url"]) if "poster_url" in data else None
            result = self.server.jobs.submit(data["title"], data["magnet"], requester=owner, poster_url=poster)
        except (ValueError, RecursionError):
            return self.reply(400, {"error": "invalid or conflicting movie submission"})
        except Exception:
            LOG.exception("Queue submission failed")
            return self.reply(503, {"error": "queue unavailable"})
        self.reply(202, {"id": result["id"], "state": result["state"]})


@contextlib.contextmanager
def listener(path, jobs):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.parent.stat().st_uid != os.geteuid() or path.parent.stat().st_mode & 0o022:
        raise ValueError("use an operator-owned socket directory without group or public write access")
    # Keep a second process from removing a live socket during startup.
    with open(path.with_suffix(".lock"), "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(mode):
                raise ValueError("socket path already contains another kind of file")
            path.unlink()
        with socketserver.UnixStreamServer(str(path), SubmitHandler) as server:
            try:
                path.chmod(0o600)
                server.jobs = jobs
                yield server
            finally:
                path.unlink(missing_ok=True)


def main():
    from .queue import Queue

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, default=Path("run/submit.sock"))
    parser.add_argument("--state", type=Path, default=Path(os.environ.get("QUENTIN_STATE", "state")))
    args = parser.parse_args()
    with listener(args.socket, Queue(args.state)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
