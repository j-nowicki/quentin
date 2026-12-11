# Chat setup

Send Quentin a direct message from an allowed Slack or Telegram account. Each platform has its own identity and private job history. You can enable either platform or both. The gateway makes outbound connections and needs no public webhook.

## Slack

1. Create a Slack app in the workspace that will run Quentin. Under **Socket Mode**, enable Socket Mode and create an app-level token with the `connections:write` scope.
2. Under **OAuth & Permissions**, add the bot token scopes `im:history` and `chat:write`. Under **Event Subscriptions**, enable events and subscribe to the `message.im` bot event. Under **App Home**, enable the Messages tab and allow users to send messages.
3. Install or reinstall the app in the workspace, then set `SLACK_APP_TOKEN` to the app-level token and `SLACK_BOT_TOKEN` to the bot OAuth token. In Slack, open the member’s profile menu and copy their member ID. Set `SLACK_ALLOWED_USERS` to the comma-separated member IDs allowed to request films.
4. Open Quentin’s Messages tab and send a title. The gateway accepts direct messages from the configured members. Channels, multi-person conversations and bot events are ignored.

[Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/) · [Direct-message events and scopes](https://docs.slack.dev/reference/events/message.im/) · [Posting messages](https://docs.slack.dev/reference/methods/chat.postMessage/)

## Telegram

1. Create a bot with BotFather using `/newbot`. Store the token in `TELEGRAM_BOT_TOKEN`.
2. Each intended user should open a private chat with the bot and send a message. The operator can obtain the numeric `message.from.id` from the official Bot API’s `getUpdates` response before starting the gateway. Use a private local client. The Bot API URL contains the bot token.
3. Set `TELEGRAM_ALLOWED_USERS` to the comma-separated numeric IDs. Run a single polling instance per bot token and remove any existing webhook through the Bot API before switching that bot to polling.

[Bot setup](https://core.telegram.org/bots/tutorial#obtain-your-bot-token) · [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)

## Container

From the repository root, build the agent and use its image as the gateway base.

```sh
docker build -f agent/Dockerfile -t quentin-agent:local .
docker build -f chat/Dockerfile --build-arg AGENT_IMAGE=quentin-agent:local -t quentin-chat:local .
```

With the broker already running, start the gateway with your operator-owned socket directory, private state volume, and an environment file readable only by the operator.

```sh
docker run --name quentin-chat --restart unless-stopped \
  --user "$(id -u):$(id -g)" --read-only --cap-drop=ALL \
  --security-opt=no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,size=256m \
  --mount "type=bind,src=$QUENTIN_SOCKET_DIR,dst=/run/quentin,readonly" \
  --mount "type=bind,src=$QUENTIN_CHAT_STATE_DIR,dst=/var/lib/quentin-chat" \
  --env-file "$QUENTIN_GATEWAY_ENV" quentin-chat:local
```

Use a non-root account that owns the broker socket. Create the private host state directory before startup. The example uses its UID/GID for the container. Include `QUENTIN_MODEL_BASE_URL`, `QUENTIN_MODEL`, optionally `QUENTIN_MODEL_API_KEY` and `QUENTIN_SUBTITLE_LANGUAGES`, and the selected messenger’s credentials and allowlist in the environment file. The model endpoint must be reachable from the gateway network. Each request gets a fresh agent subprocess. Only inference configuration, the authenticated requester identity and that requester’s recent job references are passed to it.

## Delivery and recovery

The gateway journals accepted events before acknowledging them. It checks each requester's own jobs periodically and sends updates when it observes transcoding, publication or failure. A short stage can finish between checks. Publication confirms the export to the library folder. The notification lists missing requested subtitle languages and reports whether Jellyfin has indexed the film. If the broker reports indexing is pending or unavailable, the gateway checks roughly once a minute for up to one hour and sends a separate confirmation when Jellyfin finds the file.

SQLite stores pending messages, reply delivery, and the most recently observed job states in the private state directory. A restart resumes queued work. Job submission is keyed by the torrent's info hash. Rate-limited sends are rescheduled. If a timeout or crash leaves messenger acceptance unknown, the gateway keeps the delivery marked `uncertain` or `sending` for operator inspection to avoid repeating the same alert. Message bodies are cleared from finished inbox and sent outbox records. Users can ask for current status in a new direct message.

## Automatic alternate releases

If the media worker identifies a source-specific problem such as an unsupported or damaged video, Quentin can look for up to two different releases of the same film. The gateway needs one confirmed submission from the original message. It carries forward the exact library title, original request, edition constraints and subtitle preferences, and excludes previously attempted hashes. It retains the failed job and its files.

The gateway stores the selected replacement before submitting it. After an interrupted acknowledgement it checks that exact hash under the same chat identity. A VPN outage, storage error, stalled swarm or unclassified failure leaves the job with the operator. Bulk requests without an unambiguous original receipt also stay with the operator.

The private gateway database retains the original request while its alternate-release chain is open. It clears this text after a terminal publication or when the chain stops.
