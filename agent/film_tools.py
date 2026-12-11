"""Hermes-visible film tools. All broker traffic uses one fixed Unix socket."""
import http.client
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import threading

from reader import DOMAINS, destination, read_page


SUBMIT_SOCKET = "/run/quentin/submit.sock"
TOOLSET = "quentin_movie"
TEXT = {"type": "string"}
SCHEMAS = {
    "browse_source": (
        "Read a public HTML, JSON or text page. Supported hosts: " + ", ".join(sorted(DOMAINS)),
        {"url": TEXT, "offset": {"type": "integer", "minimum": 0}}, ["url"],
    ),
    "submit_movie": (
        "Submit a selected film torrent. Supply a title including year and a BitTorrent v1 magnet URI. "
        "For an APIBay 40-hex info hash use magnet:?xt=urn:btih:<hash>. Optionally supply "
        "a direct HTTPS JPEG poster URL from IMP Awards after confirming the film and edition.",
        {"title": TEXT, "magnet": TEXT, "poster_url": TEXT}, ["title", "magnet"],
    ),
    "movie_status": (
        "Read the current state of your previously requested movie using its 40-hex receipt ID.",
        {"id": TEXT}, ["id"],
    ),
}


class LocalConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SUBMIT_SOCKET)


def trusted_requester(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:slack:[A-Z0-9]{2,40}|telegram:[0-9]{1,24})", value):
        raise ValueError("Supply QUENTIN_REQUESTER from the authenticated caller")
    return value


def broker(method, path, requester, data=None):
    conn = LocalConnection("localhost", timeout=10)
    headers = {"X-Quentin-Requester": trusted_requester(requester)}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read(8193)
        if len(raw) > 8192:
            raise ValueError("Unexpected broker response size")
        payload = json.loads(raw)
        if response.status != (202 if method == "POST" else 200):
            return {"error": str(payload.get("error", "Broker declined request"))[:320],
                    "http_status": response.status}
        if not isinstance(payload.get("id"), str) or not isinstance(payload.get("state"), str):
            raise ValueError("Broker did not return a job receipt")
        return {key: payload[key] for key in ("id", "state", "title", "detail", "subtitles", "poster",
                                              "jellyfin", "jellyfin_poster")
                if key in payload}
    finally:
        conn.close()


class Submissions:
    """Keep exact, transport-confirmed receipts or select one candidate for supervised recovery."""

    def __init__(self, recovery_title=None, receipt_path=None):
        self.recovery_title = recovery_title
        self.receipt_path = Path(receipt_path) if receipt_path else None
        self.candidate = None
        self.receipts = []
        self.lock = threading.Lock()

    def submit(self, args, requester):
        with self.lock:
            if self.recovery_title is not None:
                if self.candidate is not None or args["title"] != self.recovery_title:
                    return {"error": "Select exactly one replacement for the supplied title"}
                self.candidate = dict(args)
                return {"selected": True, "submitted": False}
            if len(self.receipts) >= 32:
                return {"error": "This request has reached its submission limit"}
            result = broker("POST", "/submit", requester, args)
            if "id" in result and "state" in result:
                receipt = {"id": result["id"], "title": args["title"]}
                if receipt not in self.receipts:
                    self.receipts.append(receipt)
                if self.receipt_path:
                    try:
                        self.save_receipts()
                    except OSError:
                        result["monitoring_warning"] = "Accepted, but the chat receipt could not be saved."
            return result

    def save_receipts(self):
        # The gateway supplies a private, per-request directory outside the Hermes profile.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.receipt_path.parent,
                                         delete=False) as handle:
            pending = Path(handle.name)
            try:
                json.dump(self.receipts, handle)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(pending, self.receipt_path)
            finally:
                pending.unlink(missing_ok=True)


def invoke(name, args, requester, submissions=None):
    if name not in SCHEMAS or not isinstance(args, dict):
        raise ValueError("Unrecognized movie tool")
    _, allowed, required = SCHEMAS[name]
    if not set(required) <= args.keys() <= allowed.keys():
        raise ValueError("Unexpected tool arguments")
    if any(not isinstance(args[key], str) for key in required):
        raise ValueError("Expected text arguments")
    if name == "browse_source":
        return read_page(**args)
    if name == "movie_status":
        if not re.fullmatch("[0-9a-f]{40}", args["id"]):
            raise ValueError("Expected a 40-character lowercase hexadecimal job ID")
        return broker("GET", "/status/" + args["id"], requester)
    if len(args["title"].encode("utf-8")) > 160 or len(args["magnet"]) > 8192:
        raise ValueError("Submission exceeds service limits")
    if "poster_url" in args:
        host, path = destination(args["poster_url"])
        if host not in {"impawards.com", "www.impawards.com"} or not re.fullmatch(
            r"/[A-Za-z0-9._/-]+\.jpe?g", path, re.IGNORECASE
        ) or ".." in path.split("/"):
            raise ValueError("Expected a direct HTTPS JPEG URL from IMP Awards")
    if submissions is not None:
        return submissions.submit(args, requester)
    return broker("POST", "/submit", requester, args)


def register_tools(registry, requester, submissions=None):
    def handler_for(name):
        def handle(args, **kwargs):
            try:
                return json.dumps(invoke(name, args, requester, submissions), ensure_ascii=False)
            except (OSError, http.client.HTTPException, ValueError):
                if name == "submit_movie":
                    return json.dumps({"error": "Submission could not be confirmed. Check its info hash before retrying."})
                return json.dumps({"error": "Request failed. Verify the source, ID or service availability."})
        return handle

    names = set(SCHEMAS)
    if submissions is not None and submissions.recovery_title is not None:
        names.remove("movie_status")
    for name in sorted(names):
        description, properties, required = SCHEMAS[name]
        if name == "submit_movie" and submissions is not None and submissions.recovery_title is not None:
            description = "Select one candidate release of the exact requested title for the service to evaluate."
        schema = {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False},
        }
        registry.register(name=name, toolset=TOOLSET, schema=schema, handler=handler_for(name))
    return names
