"""Private Slack and Telegram adapters. Ignore users outside the configured allowlists."""
import json
import re
from urllib import error, request


class RateLimit(Exception):
    def __init__(self, seconds):
        self.seconds = max(1, min(int(seconds), 86400))


class Slack:
    def __init__(self, bot_token, app_token, users, store):
        from slack_sdk import WebClient
        from slack_sdk.socket_mode import SocketModeClient
        self.api = WebClient(token=bot_token, timeout=10, retry_handlers=[])
        self.socket = SocketModeClient(app_token=app_token, web_client=self.api)
        self.users, self.store = users, store

    def accept(self, payload):
        event = payload.get("event") or {}
        user, channel, text = event.get("user"), event.get("channel"), event.get("text")
        if (payload.get("type") == "event_callback" and event.get("type") == "message"
                and event.get("channel_type") == "im" and isinstance(channel, str) and channel.startswith("D")
                and user in self.users and not event.get("bot_id") and not event.get("subtype")
                and isinstance(text, str) and 0 < len(text.strip()) <= 10000
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", payload.get("event_id") or "")):
            self.store.receive("slack/" + payload["event_id"], "slack:" + user, channel, text)

    def start(self):
        from slack_sdk.socket_mode.response import SocketModeResponse

        def on_request(client, envelope):
            if envelope.type == "events_api":
                self.accept(envelope.payload)
            client.send_socket_mode_response(SocketModeResponse(envelope_id=envelope.envelope_id))

        self.socket.socket_mode_request_listeners.append(on_request)
        self.socket.connect()

    def send(self, destination, text):
        from slack_sdk.errors import SlackApiError
        try:
            self.api.chat_postMessage(channel=destination, text=text, mrkdwn=False,
                                      unfurl_links=False, unfurl_media=False)
        except SlackApiError as problem:
            if problem.response.status_code == 429:
                raise RateLimit(problem.response.headers.get("Retry-After", 30)) from None
            raise


class Telegram:
    def __init__(self, token, users, store):
        self.token, self.users, self.store = token, users, store

    def call(self, operation, payload, timeout):
        endpoint = "https://api.telegram.org/bot" + self.token + "/" + operation
        req = request.Request(endpoint, data=json.dumps(payload).encode(),
                              headers={"Content-Type": "application/json"}, method="POST")
        try:
            with request.urlopen(req, timeout=timeout) as response:
                raw = response.read(2**20 + 1)
        except error.HTTPError as problem:
            if problem.code == 429:
                info = json.loads(problem.read(8192))
                raise RateLimit(info.get("parameters", {}).get("retry_after", 30)) from None
            raise
        if len(raw) > 2**20:
            raise ValueError("Telegram response exceeds limit")
        body = json.loads(raw)
        if not body.get("ok"):
            raise ValueError("Telegram declined the request")
        return body["result"]

    def accept(self, update):
        message = update.get("message") or {}
        user, chat, text = message.get("from") or {}, message.get("chat") or {}, message.get("text")
        identity = str(user.get("id"))
        if (chat.get("type") == "private" and chat.get("id") == user.get("id") and user.get("is_bot") is False
                and identity in self.users and isinstance(text, str) and 0 < len(text.strip()) <= 10000):
            self.store.receive("telegram/" + str(update["update_id"]), "telegram:" + identity, identity, text)

    def poll(self):
        updates = self.call("getUpdates", {"offset": self.store.cursor(), "allowed_updates": ["message"],
                                           "limit": 25, "timeout": 20}, timeout=30)
        for update in updates:
            self.accept(update)
            self.store.advance(update["update_id"] + 1)

    def send(self, destination, text):
        self.call("sendMessage", {"chat_id": destination, "text": text,
                                  "link_preview_options": {"is_disabled": True}}, timeout=10)
