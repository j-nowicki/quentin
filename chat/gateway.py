"""Receive private movie requests and deliver updates to their authenticated senders."""
import contextlib
import fcntl
import http.client
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import sqlite3
import tempfile

import recovery

from store import Store
from transports import RateLimit, Slack, Telegram


LOG = logging.getLogger("quentin.chat")
JOB_ID = re.compile(r"[a-f0-9]{40}")
SOCKET = "/run/quentin/submit.sock"
AGENT = "/opt/quentin/agent/run.py"
AGENT_PYTHON = "/opt/hermes/.venv/bin/python"
STATES = {"queued", "waiting_vpn", "waiting_space", "downloading", "downloaded", "transcoding", "publishing", "published", "failed"}


class Broker(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET)


class BrokerError(OSError):
    def __init__(self, status):
        super().__init__("broker declined the request")
        self.status = status


def broker_request(owner, method, path, payload=None):
    with contextlib.closing(Broker("localhost", timeout=5)) as client:
        headers = {"X-Quentin-Requester": owner}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        client.request(method, path, body=body, headers=headers)
        response = client.getresponse()
        data = response.read(64 * 1024 + 1)
        if response.status != (202 if method == "POST" else 200):
            raise BrokerError(response.status)
        if len(data) > 64 * 1024:
            raise OSError("broker response too large")
        return json.loads(data)


def broker_get(owner, path):
    return broker_request(owner, "GET", path)


def owned_jobs(owner):
    jobs = broker_get(owner, "/jobs")["jobs"]
    if not isinstance(jobs, list) or len(jobs) > 256:
        raise ValueError("unexpected job list")
    return [job for job in jobs if (isinstance(job, dict) and isinstance(job.get("id"), str)
                                    and JOB_ID.fullmatch(job["id"]) and isinstance(job.get("title"), str)
                                    and 1 <= len(job["title"].encode("utf-8")) <= 160)]


def agent_environment(owner, jobs):
    # The model credential belongs to inference. Messaging credentials and host
    # environment belong exclusively to the gateway process.
    env = {"PATH": "/opt/hermes/.venv/bin:/usr/local/bin:/usr/bin:/bin", "PYTHONPATH": "/opt/hermes",
           "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8",
           "QUENTIN_REQUESTER": owner,
           "QUENTIN_RECENT_JOBS": json.dumps([{"id": j["id"], "title": str(j.get("title", ""))[:160]}
                                             for j in jobs[:8]])}
    for name in ("QUENTIN_MODEL", "QUENTIN_MODEL_BASE_URL", "QUENTIN_MODEL_API_KEY", "QUENTIN_SUBTITLE_LANGUAGES"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def run_agent(owner, message, jobs, **settings):
    env = agent_environment(owner, jobs)
    env.update(settings)
    process = subprocess.run([AGENT_PYTHON, AGENT], input=message, encoding="utf-8",
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             env=env, timeout=900, check=True)
    reply = process.stdout.strip()
    if not reply:
        raise ValueError("empty agent reply")
    return reply if settings.get("QUENTIN_RECOVERY_MODE") == "select" else reply[:3500]


def allowed(owner, transports):
    platform, _, user = owner.partition(":")
    return platform in transports and user in transports[platform].users


def process_message(store, transports):
    row = store.next_message()
    if not row:
        return False
    event, owner, text = row
    if not allowed(owner, transports):
        store.finish_message(event, owner, None)
        return True
    try:
        recent = owned_jobs(owner)
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        recent = []
    with tempfile.TemporaryDirectory(prefix="quentin-receipt-") as directory:
        path = Path(directory) / "receipts.json"
        try:
            reply = run_agent(owner, text, recent, QUENTIN_RECEIPT_PATH=str(path))
        except (OSError, ValueError, subprocess.SubprocessError) as failure:
            LOG.warning("Agent did not return a reply (%s)", type(failure).__name__)
            reply = "I couldn’t finish that request. You can ask me to check your recent jobs."
        source = recovery.receipt(path)
    store.finish_message(event, owner, reply, source=source, languages=os.getenv("QUENTIN_SUBTITLE_LANGUAGES", "en"))
    return True


def observe_owner(owner, store):
    jobs = owned_jobs(owner)
    for job in jobs:
        recovery.plan(store, owner, job)
    for job_id in store.discover(owner, jobs):
        record = broker_get(owner, "/status/" + job_id)
        if record.get("id") != job_id or record.get("state") not in STATES:
            raise ValueError("invalid broker receipt")
        language_setting = os.environ.get("QUENTIN_SUBTITLE_LANGUAGES", "en")
        requested = list(dict.fromkeys(code.strip().lower() for code in language_setting.split(",") if code.strip()))
        store.observe(owner, record, requested)


def process_recovery(store, transports):
    job = recovery.next_attempt(store)
    if not job:
        return False
    owner = job["owner"]
    if not allowed(owner, transports) or not job["request"]:
        recovery.finish(store, job)
        return True
    try:
        # Recheck the live trigger even after an interrupted selection. An
        # operator may have retried the original or changed its state.
        source = broker_get(owner, "/status/" + job["trigger_id"])
        if (source.get("state") != "failed" or source.get("error_code") not in recovery.SOURCE_ERRORS
                or source.get("id") != job["trigger_id"] or source.get("title") != job["title"]):
            recovery.finish(store, job)
            return True
        if job["state"] == "select":
            existing = [j for j in owned_jobs(owner) if j["title"] == job["title"]]
            if any(j["state"] != "failed" for j in existing):
                recovery.finish(store, job)
                return True
            omitted = recovery.excluded(store, job) | {j["id"] for j in existing}
            raw = run_agent(owner, recovery.selection_prompt(job, omitted), [],
                            QUENTIN_RECOVERY_MODE="select", QUENTIN_RECOVERY_TITLE=job["title"],
                            QUENTIN_SUBTITLE_LANGUAGES=job["languages"])
            candidate, target = recovery.validate_candidate(raw, job["title"], omitted)
            recovery.hold_candidate(store, job, candidate, target)
            return True
        # The candidate is frozen on disk before the first POST. A crash or
        # timeout reconciles this one hash. No additional candidate is generated.
        try:
            result = broker_get(owner, "/status/" + job["target"])
        except BrokerError as failure:
            if failure.status != 404:
                raise
            result = broker_request(owner, "POST", "/submit", json.loads(job["candidate"]))
        if result.get("id") != job["target"]:
            raise ValueError("unexpected recovery receipt")
        if "title" in result and result["title"] != job["title"]:
            raise ValueError("recovery receipt title mismatch")
        recovery.finish(store, job, submitted=True)
    except BrokerError as failure:
        if 400 <= failure.status < 500 and failure.status != 429:
            recovery.finish(store, job)
        else:
            recovery.defer(store, job)
    except (OSError, http.client.HTTPException):
        recovery.defer(store, job)
    except (ValueError, KeyError, sqlite3.IntegrityError, subprocess.SubprocessError):
        recovery.finish(store, job)
    return True


def notify(store, transports):
    for owner in store.owners():
        if allowed(owner, transports):
            try:
                observe_owner(owner, store)
            except (OSError, ValueError, KeyError, http.client.HTTPException) as failure:
                LOG.warning("Could not read job statuses (%s)", type(failure).__name__)


def deliver(store, transports):
    row = store.claim_delivery()
    if not row:
        return False
    key, owner, destination, body = row
    if not allowed(owner, transports):
        store.finish_delivery(key, "disabled")
        return True
    try:
        transports[owner.split(":", 1)[0]].send(destination, body[:3500])
    except RateLimit as failure:
        store.finish_delivery(key, "pending", failure.seconds)
    except Exception as failure:
        # A timeout can follow remote acceptance. Blind retry would duplicate
        # an alert. Preserve the journal entry for operator inspection.
        LOG.warning("Messenger delivery uncertain (%s)", type(failure).__name__)
        store.finish_delivery(key, "uncertain")
    else:
        store.finish_delivery(key, "sent")
    return True


def users(name, pattern):
    values = {s.strip() for s in os.getenv(name, "").split(",") if s.strip()}
    if not values or not all(re.fullmatch(pattern, item) for item in values):
        raise ValueError("configure the explicit user ID allowlist in " + name)
    return values


def adapters(store):
    result = {}
    if os.getenv("SLACK_BOT_TOKEN") or os.getenv("SLACK_APP_TOKEN"):
        if not os.getenv("SLACK_BOT_TOKEN") or not os.getenv("SLACK_APP_TOKEN"):
            raise ValueError("Slack requires both SLACK_BOT_TOKEN and SLACK_APP_TOKEN")
        result["slack"] = Slack(os.environ["SLACK_BOT_TOKEN"], os.environ["SLACK_APP_TOKEN"],
                                users("SLACK_ALLOWED_USERS", r"[UW][A-Z0-9]{1,39}"), store)
    if os.getenv("TELEGRAM_BOT_TOKEN"):
        result["telegram"] = Telegram(os.environ["TELEGRAM_BOT_TOKEN"],
                                      users("TELEGRAM_ALLOWED_USERS", r"[1-9][0-9]{0,19}"), store)
    if not result:
        raise ValueError("configure Slack, Telegram or both")
    return result


def repeat(stop, action, delay, drain=False):
    while not stop.is_set():
        try:
            did_work = action()
        except Exception as failure:
            # Provider exceptions may contain a private token in the URL.
            LOG.warning("Gateway operation failed (%s)", type(failure).__name__)
            stop.wait(5)
            continue
        if not drain or not did_work:
            stop.wait(delay)


def serve(store):
    transports = adapters(store)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    operations = [(lambda: process_message(store, transports), 1, True),
                  (lambda: deliver(store, transports), 1, True),
                  (lambda: process_recovery(store, transports), 2, True),
                  (lambda: notify(store, transports), 15, False)]
    if "telegram" in transports:
        operations.append((transports["telegram"].poll, 0.2, False))
    if "slack" in transports:
        transports["slack"].start()
    for action, delay, drain in operations:
        threading.Thread(target=repeat, args=(stop, action, delay, drain), daemon=True).start()
    try:
        stop.wait()
    finally:
        if "slack" in transports:
            transports["slack"].socket.close()


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("slack_sdk").setLevel(logging.CRITICAL)
    state = Path(os.getenv("QUENTIN_CHAT_STATE", "/var/lib/quentin-chat"))
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "gateway.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        serve(Store(state / "gateway.sqlite3"))


if __name__ == "__main__":
    main()
