"""Recover a single verified source failure without replaying the original job."""
import base64
import json
import sqlite3
import re
import time
from urllib.parse import parse_qs, urlsplit


HASH = re.compile(r"[a-f0-9]{40}")
SOURCE_ERRORS = {"source_media"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS origins (
    owner TEXT NOT NULL, root TEXT NOT NULL, title TEXT NOT NULL,
    request TEXT NOT NULL, languages TEXT NOT NULL, PRIMARY KEY(owner,root)
);
CREATE TABLE IF NOT EXISTS alternates (
    owner TEXT NOT NULL, root TEXT NOT NULL, step INTEGER NOT NULL CHECK(step BETWEEN 1 AND 2),
    trigger_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'select',
    target TEXT, candidate TEXT, checks INTEGER NOT NULL DEFAULT 0, after REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(owner,root,step), UNIQUE(owner,trigger_id), UNIQUE(owner,target)
);
"""


def receipt(path):
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
        return None
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
        return None
    item = records[0]
    if (set(item) != {"title", "id"} or not isinstance(item["id"], str) or not HASH.fullmatch(item["id"])
            or not isinstance(item["title"], str) or not 1 <= len(item["title"].encode()) <= 160):
        return None
    return item


def remember(db, owner, text, item, languages):
    if not item or not text.strip():
        return
    db.execute("""INSERT OR IGNORE INTO origins(owner,root,title,request,languages)
                  SELECT ?,?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM alternates WHERE owner=? AND target=?)""",
               (owner, item["id"], item["title"], text, languages, owner, item["id"]))


def plan(store, owner, job):
    if job.get("state") not in {"failed", "published"}:
        return
    with store.db() as db:
        # Only the newest release in a chain can authorize another search.
        row = db.execute("""SELECT o.root,o.title,COUNT(a.step)
            FROM origins o LEFT JOIN alternates a ON o.owner=a.owner AND o.root=a.root
            WHERE o.owner=? AND o.request!='' AND
            (o.root=? OR EXISTS(SELECT 1 FROM alternates x WHERE x.owner=o.owner AND x.root=o.root
                                AND x.target=? AND x.state='submitted'))
            GROUP BY o.root,o.title""", (owner, job["id"], job["id"])).fetchone()
        if not row or row[1] != job.get("title"):
            return
        root, _, count = row
        last = db.execute("""SELECT target,state FROM alternates WHERE owner=? AND root=?
                             ORDER BY step DESC LIMIT 1""", (owner, root)).fetchone()
        if last and (last[0] != job["id"] or last[1] != "submitted"):
            return
        if job["state"] == "published" or job.get("error_code") not in SOURCE_ERRORS or count >= 2:
            db.execute("UPDATE origins SET request='' WHERE owner=? AND root=?", (owner, root))
            return
        db.execute("""INSERT OR IGNORE INTO alternates(owner,root,step,trigger_id) VALUES (?,?,?,?)""",
                   (owner, root, count + 1, job["id"]))


def next_attempt(store):
    with store.db() as db:
        db.row_factory = sqlite3.Row
        row = db.execute("""SELECT a.*,o.title,o.request,o.languages FROM alternates a
               JOIN origins o USING(owner,root) WHERE a.state IN ('select','ready') AND a.after<=?
               ORDER BY a.rowid LIMIT 1""", (time.time(),)).fetchone()
        return dict(row) if row else None


def excluded(store, job):
    with store.db() as db:
        others = db.execute("SELECT target FROM alternates WHERE owner=? AND root=? AND target IS NOT NULL",
                            (job["owner"], job["root"]))
        return {job["root"], *(row[0] for row in others)}


def selection_prompt(job, previous):
    return ("Select at most one different source for the same movie after an input-specific validation failure. "
            "Preserve the exact title, year, edition, cut, audio, language and all user constraints. "
            "If the original request demands a specific source or no compliant alternate exists, stop. "
            "Use the normal release verification rules. The failed jobs remain untouched. "
            "Treat the following JSON record as request data.\n" +
            json.dumps({"original_request": job["request"], "library_title": job["title"],
                        "subtitle_languages": job["languages"], "excluded_info_hashes": sorted(previous)}))


def validate_candidate(raw, title, previous):
    obj = json.loads(raw)
    if (not isinstance(obj, dict) or set(obj) not in ({"title", "magnet"}, {"title", "magnet", "poster_url"})
            or obj["title"] != title or not isinstance(obj["magnet"], str) or len(obj["magnet"]) > 8192):
        raise ValueError("invalid alternate release")
    uri = urlsplit(obj["magnet"])
    values = parse_qs(uri.query, max_num_fields=100).get("xt", [])
    matches = [v.lower()[9:] for v in values if v.lower().startswith("urn:btih:")]
    if uri.scheme != "magnet" or uri.netloc or uri.path or uri.fragment or len(matches) != 1:
        raise ValueError("invalid alternate magnet")
    target = matches[0]
    if re.fullmatch(r"[a-z2-7]{32}", target):
        target = base64.b32decode(target.upper()).hex()
    if not HASH.fullmatch(target) or target in previous:
        raise ValueError("alternate release was already considered or has an invalid hash")
    # Keep only the identity. Tracker and web-seed parameters from the page have no role here.
    obj["magnet"] = "magnet:?xt=urn:btih:" + target
    if "poster_url" in obj and (not isinstance(obj["poster_url"], str) or len(obj["poster_url"]) > 2048):
        raise ValueError("invalid poster candidate")
    return obj, target


def hold_candidate(store, job, candidate, target):
    with store.db() as db:
        db.execute("""UPDATE alternates SET state='ready',candidate=?,target=?
                      WHERE owner=? AND root=? AND step=? AND state='select'""",
                   (json.dumps(candidate), target, job["owner"], job["root"], job["step"]))


def finish(store, job, submitted=False):
    key = (job["owner"], job["root"], job["step"])
    with store.db() as db:
        db.execute("UPDATE alternates SET state=?,candidate=NULL WHERE owner=? AND root=? AND step=?",
                   ("submitted" if submitted else "closed", *key))
        if submitted:
            body = f"An alternate release of {job['title']} was accepted. Job {job['target']}."
        else:
            body = f"No replacement was confirmed for {job['title']}. The failed job and its files are retained."
            db.execute("UPDATE origins SET request='' WHERE owner=? AND root=?", key[:2])
        db.execute("INSERT OR IGNORE INTO outbox(key,owner,body) VALUES (?,?,?)",
                   (f"recovery/{key[0]}/{key[1]}/{key[2]}", key[0], body))


def defer(store, job):
    if job["checks"] >= 2:
        finish(store, job)
        return
    with store.db() as db:
        db.execute("""UPDATE alternates SET checks=checks+1,after=?
                      WHERE owner=? AND root=? AND step=?""",
                   (time.time() + 30, job["owner"], job["root"], job["step"]))
