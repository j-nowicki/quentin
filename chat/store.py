"""Private, durable inbox and delivery journal for one Quentin gateway."""
import contextlib
import sqlite3
import time

import recovery


def publication_details(job, requested):
    notes = []
    subtitles = job.get("subtitles")
    if isinstance(subtitles, list):
        available = {str(code).lower() for code in subtitles}
        if available:
            notes.append("Published subtitles: " + ", ".join(sorted(available)) + ".")
        missing = [code for code in requested if code not in available]
        if missing:
            notes.append("Missing requested subtitles: " + ", ".join(missing) + ".")
    else:
        notes.append("Subtitle availability was not confirmed.")
    indexed = job.get("jellyfin")
    notes.append({
        "indexed": "Jellyfin has indexed the film.",
        "awaiting_index": "Jellyfin has not indexed the file yet.",
        "unavailable": "Jellyfin did not confirm indexing.",
        "configuration_error": "The Jellyfin index check needs configuration.",
    }.get(indexed, "Jellyfin indexing was not checked."))
    return " ".join(notes)


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS chats (
                    owner TEXT PRIMARY KEY, destination TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    event TEXT PRIMARY KEY, owner TEXT NOT NULL, message TEXT NOT NULL,
                    finished INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    owner TEXT NOT NULL, hash TEXT NOT NULL, state TEXT NOT NULL DEFAULT '', attempt INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(owner, hash)
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    key TEXT PRIMARY KEY, owner TEXT NOT NULL, body TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', next_try REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER);
            """)
            db.executescript(recovery.SCHEMA)
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            for name in ("next_index_check", "index_deadline"):
                if name not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} REAL NOT NULL DEFAULT 0")

    @contextlib.contextmanager
    def db(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=2)) as db:
            with db:
                yield db

    def receive(self, event, owner, destination, message):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO inbox(event,owner,message) VALUES (?,?,?)", (event, owner, message))
            db.execute("INSERT INTO chats VALUES (?,?) ON CONFLICT(owner) DO UPDATE SET destination=excluded.destination",
                       (owner, destination))

    def cursor(self):
        with self.db() as db:
            row = db.execute("SELECT value FROM settings WHERE key='telegram_offset'").fetchone()
            return row[0] if row else 0

    def advance(self, cursor):
        with self.db() as db:
            db.execute("INSERT INTO settings VALUES ('telegram_offset',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (cursor,))

    def next_message(self):
        with self.db() as db:
            return db.execute("SELECT event,owner,message FROM inbox WHERE finished=0 ORDER BY rowid LIMIT 1").fetchone()

    def finish_message(self, event, owner, reply, *, source=None, languages="en"):
        with self.db() as db:
            if source:
                row = db.execute("SELECT message FROM inbox WHERE event=? AND owner=?", (event, owner)).fetchone()
                if row:
                    recovery.remember(db, owner, row[0], source, languages)
            if reply:
                db.execute("INSERT OR IGNORE INTO outbox(key,owner,body) VALUES (?,?,?)", ("reply/" + event, owner, reply))
            db.execute("UPDATE inbox SET finished=1,message='' WHERE event=?", (event,))

    def owners(self):
        with self.db() as db:
            return [row[0] for row in db.execute("SELECT owner FROM chats")]

    def discover(self, owner, jobs):
        with self.db() as db:
            db.executemany("INSERT OR IGNORE INTO jobs(owner,hash) VALUES (?,?)", [(owner, job["id"]) for job in jobs])
            for job in jobs:
                if job.get("state") != "failed":
                    db.execute("UPDATE jobs SET state='', attempt=attempt+1 WHERE owner=? AND hash=? AND state='failed'",
                               (owner, job["id"]))
            now = time.time()
            rows = db.execute("""SELECT hash FROM jobs WHERE owner=? AND
                (state NOT IN ('published','failed') OR
                (state='published' AND next_index_check<=? AND index_deadline>?))""", (owner, now, now))
            return [row[0] for row in rows]

    def observe(self, owner, job, requested):
        state = job["state"]
        title = job.get("title") or job["id"]
        notifications = {"transcoding": "is being transcoded", "published": "was published to your library folder",
                         "failed": "could not be processed"}
        target = (owner, job["id"])
        with self.db() as db:
            before = db.execute("SELECT state, attempt, index_deadline FROM jobs WHERE owner=? AND hash=?", target).fetchone()
            previous, attempt, deadline = before or ("", 0, 0)
            prefix = f"job/{owner}/{job['id']}/{attempt}/"
            if previous != state:
                db.execute("""INSERT INTO jobs(owner,hash,state) VALUES (?,?,?)
                              ON CONFLICT(owner,hash) DO UPDATE SET state=excluded.state""", (*target, state))
                if state in notifications:
                    body = f"{title} {notifications[state]}. Job {job['id']}."
                    if state == "published":
                        body += " " + publication_details(job, requested)
                    db.execute("INSERT OR IGNORE INTO outbox(key,owner,body) VALUES (?,?,?)", (prefix + state, owner, body))
            if state == "published":
                indexed = job.get("jellyfin")
                now = time.time()
                if previous != state and indexed in {"awaiting_index", "unavailable"}:
                    deadline = now + 3600
                elif previous == state and deadline and indexed == "indexed":
                    body = f"Jellyfin has indexed {title}. Job {job['id']}."
                    db.execute("INSERT OR IGNORE INTO outbox(key,owner,body) VALUES (?,?,?)", (prefix + "indexed", owner, body))
                if indexed not in {"awaiting_index", "unavailable"}:
                    deadline = 0
                db.execute("UPDATE jobs SET next_index_check=?, index_deadline=? WHERE owner=? AND hash=?",
                           (now + 60, deadline, *target))

    def claim_delivery(self):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT o.key,o.owner,c.destination,o.body
                FROM outbox o JOIN chats c ON c.owner=o.owner
                WHERE o.status='pending' AND o.next_try<=? ORDER BY o.rowid LIMIT 1""", (time.time(),)).fetchone()
            if row:
                db.execute("UPDATE outbox SET status='sending' WHERE key=?", (row[0],))
            return row

    def finish_delivery(self, key, status, delay=0):
        with self.db() as db:
            db.execute("UPDATE outbox SET status=?, next_try=?, body=CASE WHEN ?='sent' THEN '' ELSE body END WHERE key=?",
                       (status, time.time() + delay, status, key))
