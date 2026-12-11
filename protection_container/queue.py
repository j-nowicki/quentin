"""Private, durable movie intake queue shared by the broker and the operator's worker."""

import base64
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
from urllib.parse import parse_qsl, urlsplit

HASH = re.compile(r"[0-9a-f]{40}")
PUBLIC = "id, title, state, detail, error_code"
STATES = {"queued", "waiting_vpn", "downloading", "downloaded", "transcoding", "publishing", "published", "failed"}


def magnet_hash(magnet):
    if not isinstance(magnet, str) or not 1 <= len(magnet) <= 8192 or not magnet.isascii():
        raise ValueError("Invalid magnet link")
    if any(ord(c) < 33 or ord(c) == 127 for c in magnet):
        raise ValueError("Invalid whitespace in magnet link")
    url = urlsplit(magnet)
    if url.scheme != "magnet" or url.netloc or url.path or url.fragment:
        raise ValueError("Expected a magnet URI")
    hashes = set()
    for key, value in parse_qsl(url.query, max_num_fields=100):
        if key.lower() == "xt" and value.lower().startswith("urn:btih:"):
            value = value[9:].lower()
            if re.fullmatch(r"[a-z2-7]{32}", value):
                value = base64.b32decode(value.upper()).hex()
            if not HASH.fullmatch(value):
                raise ValueError("Invalid BitTorrent v1 info hash")
            hashes.add(value)
    if len(hashes) != 1:
        raise ValueError("A single BitTorrent v1 info hash is required")
    return hashes.pop()


def movie_title(value):
    if not isinstance(value, str):
        raise ValueError("Movie title must be text")
    value = unicodedata.normalize("NFC", value.strip())
    if (not value or len(value.encode("utf-8")) > 160 or not value[0].isalnum()
            or value.endswith(".") or any(not (c.isalnum() or c in " .,'’()!&+-_") for c in value)):
        raise ValueError("Use a short movie title with letters, numbers, spaces and simple punctuation")
    return value


def requester_id(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or any(
        unicodedata.category(char).startswith("C") for char in value
    ):
        raise ValueError("Invalid requester identity")
    return value


def public_job(row):
    fields = {key: row[key] for key in ("id", "title", "state", "detail")}
    if row["state"] == "failed" and row["error_code"] == "source_media":
        fields["error_code"] = "source_media"
    if row["state"] == "published":
        receipt = json.loads(row["receipt"]) if row["receipt"] else {}
        names = receipt.get("files", {})
        prefix = row["title"] + "."
        fields["subtitles"] = sorted(name[len(prefix):-4] for name in names
                                     if name.startswith(prefix) and name.endswith(".srt"))
        fields["poster"] = "poster.jpg" in names
    return fields


class Queue:
    def __init__(self, state_directory):
        self.root = Path(state_directory).expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("QUENTIN_STATE must be owned by this account and have permissions 0700")
        self.database = self.root / "jobs.sqlite3"
        if self.database.is_symlink():
            raise ValueError("The queue database must not be a symbolic link")
        self.database.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, title_key TEXT NOT NULL,
                magnet TEXT, state TEXT NOT NULL, detail TEXT, receipt TEXT
            )""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_title ON jobs(title_key)
                          WHERE state != 'failed'""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            if "poster_url" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN poster_url TEXT")
            if "error_code" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN error_code TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS requests (
                requester TEXT NOT NULL, id TEXT NOT NULL REFERENCES jobs(id), PRIMARY KEY(requester,id)
            )""")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.database, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def submit(self, title, magnet, *, requester=None, poster_url=None):
        title = movie_title(title)
        job_id = magnet_hash(magnet)
        title_key = unicodedata.normalize("NFKC", title).casefold()
        if requester is not None:
            requester_id(requester)
        if poster_url is not None:
            if not isinstance(poster_url, str) or not 1 <= len(poster_url) <= 2048:
                raise ValueError("Invalid poster URL")
            parsed = urlsplit(poster_url)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.port not in (443, None)):
                raise ValueError("Expected an HTTPS poster URL")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT title_key FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row and row["title_key"] != title_key:
                raise ValueError("This release already has a different title")
            if not row:
                try:
                    db.execute("INSERT INTO jobs(id,title,title_key,magnet,state,poster_url) VALUES(?,?,?,?,'queued',?)",
                               (job_id, title, title_key, magnet, poster_url))
                except sqlite3.IntegrityError as exc:
                    raise ValueError("Another release already uses this library title") from exc
            if requester is not None:
                db.execute("INSERT OR IGNORE INTO requests(requester,id) VALUES(?,?)", (requester, job_id))
        return self.status(job_id)

    def status(self, job_id):
        if not isinstance(job_id, str) or not HASH.fullmatch(job_id):
            raise ValueError("Invalid job ID")
        with self.connect() as db:
            row = db.execute(f"SELECT {PUBLIC},receipt FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            return public_job(row)

    def for_requester(self, requester, job_id=None):
        requester_id(requester)
        if job_id is not None and (not isinstance(job_id, str) or not HASH.fullmatch(job_id)):
            raise KeyError("Unknown job")
        with self.connect() as db:
            sql = (f"SELECT {PUBLIC},receipt FROM jobs JOIN requests USING(id) "
                   "WHERE requests.requester=?")
            if job_id is not None:
                row = db.execute(sql + " AND jobs.id=?", (requester, job_id)).fetchone()
                if row is None:
                    raise KeyError(job_id)
                return public_job(row)
            rows = db.execute(sql + " ORDER BY requests.rowid DESC LIMIT 100", (requester,))
            return [public_job(row) for row in rows]

    def claim(self, current, next_state):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE state=? ORDER BY rowid LIMIT 1", (current,)).fetchone()
            if row:
                db.execute("UPDATE jobs SET state=?,detail=NULL WHERE id=?", (next_state, row["id"]))
                return dict(row)
        return None

    def transition(self, job_id, state, *, detail=None, receipt=None, error_code=None):
        if state not in STATES:
            raise ValueError("Unknown job state")
        with self.connect() as db:
            db.execute("""UPDATE jobs SET state=?,detail=?,error_code=?,receipt=COALESCE(?,receipt),
                          magnet=CASE WHEN ?='published' THEN NULL ELSE magnet END WHERE id=?""",
                       (state, detail, error_code, json.dumps(receipt) if receipt is not None else None, state, job_id))

    def recover(self):
        # The operator's exclusive worker lock and orphan-container cleanup precede this step.
        with self.connect() as db:
            db.execute("UPDATE jobs SET state='queued' WHERE state='downloading'")
            db.execute("UPDATE jobs SET state='downloaded' WHERE state='transcoding'")
            return [dict(row) for row in db.execute("SELECT * FROM jobs WHERE state='publishing'")]

    def network_available(self, available):
        source, target = ("waiting_vpn", "queued") if available else ("queued", "waiting_vpn")
        with self.connect() as db:
            db.execute("UPDATE jobs SET state=?,detail=NULL WHERE state=?", (target, source))

    def retry_failed(self, job_id):
        if self.status(job_id)["state"] != "failed":
            raise ValueError("Only a failed job can be retried")
        with self.connect() as db:
            try:
                updated = db.execute("""UPDATE jobs SET state='queued',detail=NULL,receipt=NULL,error_code=NULL
                                        WHERE id=? AND state='failed'""", (job_id,))
            except sqlite3.IntegrityError as exc:
                raise ValueError("Another release already uses this library title") from exc
            if not updated.rowcount:
                raise ValueError("Job state changed")
        return self.status(job_id)

    def published_jobs(self):
        with self.connect() as db:
            return [public_job(row) for row in db.execute(
                f"SELECT {PUBLIC},receipt FROM jobs WHERE state='published' ORDER BY rowid")]
