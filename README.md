# Quentin

**Turn idle compute into movie night.** Message Quentin *“Add Sintel (2010) to my library with English subtitles.”* A local language model looks for a suitable torrent. Your spare machine downloads it, rebuilds the movie frame by frame and puts it in the folder your Jellyfin or Plex server watches. You can ask for any title. Availability depends on finding a matching release with reachable peers.

Queue a few films before dinner. Up to three can download at once, while one uses the encoder. Quentin sends a private update when the file reaches your library and tells you which requested subtitles made it. Connect Jellyfin's API to confirm that the movie actually appears in its index.

![A Polish-language Slack conversation in which Quentin queues Fractured and reports on subtitles and two earlier requests.](docs/images/quentin-slack.png)

*From Quentin's original Slack deployment. The reply shows the selected release, subtitle coverage and queue status.*

## What you need

- A Linux machine with Docker Engine, Docker Compose and enough storage for the movies being processed. The model and chat service can run on a separate machine from the downloader and library.
- A local model provider with an OpenAI-compatible endpoint and a model that supports tool calls. An open-weight model lets you choose its behavior, context size and hardware budget. One example is Qwen 3.8 Flash Next Q6 abliterated. Enter the exact model ID reported by your provider.
- A Slack app **or** a Telegram bot, with the IDs of the people allowed to use it. Both can run at once. The bot accepts private messages.
- A writable movie folder watched by Jellyfin or Plex. Select direct torrent networking or supply a running Gluetun VPN container. English subtitles are the default. Choose additional languages during setup.

## Get started

Download the source and the Docker image archive for your Linux machine from [Quentin releases](https://github.com/j-nowicki/quentin/releases). Choose `amd64` for Intel or AMD and `arm64` for 64-bit ARM. In the directory containing both downloads, run:

```sh
tar -xzf quentin-source.tar.gz
docker load -i quentin-images-linux-amd64.tar.gz  # use the arm64 archive on ARM
cd quentin
python3 setup.py --local-images --start
```

For example, if Ollama runs on the Docker host and is reachable from its container network, enter `http://host.docker.internal:11434/v1` for the provider URL. Choose a tool-capable model already installed there. The model determines how it handles a request, so you can select the weights and behavior you prefer. [Ollama local API](https://docs.ollama.com/api/openai-compatibility) · [Ollama tool calling](https://docs.ollama.com/capabilities/tool-calling)

To build the images yourself from a Git checkout:

```sh
sh scripts/build-images.sh
python3 setup.py --local-images --start
```

Send a movie title and year from an allowed account. The first receipt includes a job ID. Ask *“What happened to my movie?”* to check its progress. Media processing continues even when the model is idle. See the [one- and two-machine installation guide](docs/setup.md) and [Slack and Telegram setup](chat/README.md).

## From search to screen

1. **Find a release.** Quentin runs on Hermes. A read-only text browser checks APIBay first and 1337x as a fallback. The movie skill looks for native 1080p-class SDR, the original language on the first audio track, a plausible file list and release-specific technical evidence. The model can submit a torrent and look up its requester's jobs. It has no shell, Docker socket or library mount.
2. **Download in a fresh Protection Container.** A separate worker starts a disposable, unprivileged libtorrent container for each download attempt. It checks the hash and file list, selects the feature and looks for matching subtitle sidecars. It writes only to that job's scratch directory. In VPN mode the downloader shares the chosen VPN container's network. If the gateway becomes unhealthy, the worker stops downloading and waits.
3. **Rebuild the movie offline.** FFmpeg decodes the selected video and audio and writes a new H.264/AAC stereo MP4. Embedded attachments, extra tracks, chapters and source metadata drop out. A fresh, network-disabled container probes the result, checks timing and decodes the entire output before publication. Matching SRT subtitles go through a separate text parser. A supported theatrical poster, when supplied, is decoded and re-encoded in isolation.
4. **Publish the verified files.** The worker installs a `Title (Year)/` directory in one filesystem operation. Jellyfin and Plex can scan the MP4, language-tagged SRT files and optional `poster.jpg`. Plex uses its normal folder scanner. The optional Jellyfin integration checks the indexed file path.

If a selected release contains invalid media, the gateway can ask Quentin for up to two alternative releases for the same single-film request. It carries the original brief forward and excludes previous attempts. An unavailable VPN keeps the existing job waiting. A missing subtitle is reported by language. The downloader currently imports matching SRT sidecars included in the torrent.

### What the Protection Container protects

The original download stays outside the library. Media parsers run with a read-only container filesystem, resource limits, dropped Linux capabilities and no network. Only a verified output is eligible for publication. The runtime removes the processing containers when their work ends. Successful jobs release their scratch space. **Failed jobs keep their files** so an operator can inspect or retry them.

These controls reduce exposure to malicious media. Containers depend on the host kernel, FFmpeg is a parser, and writable mounts persist when a container is removed. Keep the host and images patched, and use torrents you have permission to download. [Docker security](https://docs.docker.com/engine/security/) · [FFmpeg transcoding](https://ffmpeg.org/ffmpeg.html#Transcoding)

## Project layout

| Directory | What it contains |
| --- | --- |
| [agent](agent/) | Pinned Hermes runtime, movie tools and restricted text browser |
| [skills/jellyfin-movie](skills/jellyfin-movie/SKILL.md) | English release-selection procedure and search sources |
| [protection_container](protection_container/) | Requester-scoped broker, durable queue, downloader, isolated encoder and publisher |
| [chat](chat/) | Private Slack and Telegram gateways and job notifications |
| [tests](tests/) | Access-control checks, processing and recovery tests, and an offline Docker smoke test |

Quentin's original code is available under [Apache-2.0](LICENSE). Hermes, libtorrent, FFmpeg and the operating-system packages in the images retain their own licenses. The FFmpeg image uses Debian's build with the libx264 encoder. [FFmpeg licensing](https://ffmpeg.org/legal.html)
