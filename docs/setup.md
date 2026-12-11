# Install Quentin

Use one Linux machine for everything, or put chat and inference near your GPU and run downloads and media processing on a separate Linux host. The model server can live on another device in either layout.

## One machine

Install Python 3.10 or later, Git, Docker Engine and its Compose plugin. Run the wizard as the ordinary account that will operate Quentin. That account needs access to a local, rootful Docker Engine with ordinary UID mapping. The worker launches disposable containers through this socket. Treat Docker access as administrator-level access. [Docker daemon access](https://docs.docker.com/engine/security/protect-access/)

Download the source archive, the image archive for your CPU and `SHA256SUMS` from the same [Quentin release](https://github.com/j-nowicki/quentin/releases). From the folder containing the downloads:

```sh
sha256sum --check --ignore-missing SHA256SUMS
tar -xzf quentin-source.tar.gz
docker load -i quentin-images-linux-amd64.tar.gz  # use arm64 on 64-bit ARM
cd quentin
python3 setup.py --local-images --start
```

Choose **all**. The wizard asks for these settings:

- **Model.** Start a local model with tool calling on an OpenAI-compatible chat-completions server. Enter its base URL (usually ending in `/v1`), its exact model ID and an API key if required. The model and weights are supplied by your provider. If it runs on the Docker host, use `host.docker.internal` and configure the provider to accept connections from the Docker network. A loopback-only listener is unreachable from the chat container.
- **Messenger.** Choose Slack, Telegram or both. Supply the bot credentials and the individual member IDs allowed to DM Quentin. Treat each connected identity as a separate viewer. Follow the [Slack and Telegram setup guide](../chat/README.md).
- **Movie library.** Select an existing or new directory writable by the operator. Point your Jellyfin or Plex movie library at that directory and enable scanning. Keep it separate from Quentin's private runtime directory.
- **Subtitles.** Enter up to eight two-letter language codes in order, for example `en,fr`. English is the default. The worker publishes validated matching SRTs when available.
- **Network.** Select direct BitTorrent or a dedicated Gluetun VPN gateway. See [download routing](#download-routing).
- **Jellyfin confirmation.** For confirmation inside Jellyfin, enter its reachable URL, API key and the movie directory as Jellyfin sees it. For example, a host library of `/srv/movies` mounted into Jellyfin as `/media/movies` needs `/media/movies` for this last answer. A host-based Jellyfin server must be reachable over the Docker host gateway or LAN. Press Enter at the URL prompt for file publication only, including Plex setups.

Choose a short runtime path on the Linux host's native filesystem. The wizard checks that it can create a Unix socket there. Some file shares expose ordinary files but cannot host the broker socket.

The wizard creates private runtime directories and a local, ignored `.env` with mode 0600. It records the operator's UID, primary GID and the socket's actual GID. It reuses existing library contents. Run `python3 setup.py` without `--start` to configure first, then run `python3 setup.py --start` when you want to launch. Rerunning the wizard preserves your existing configuration. To change it, edit the generated double-quoted values locally, keeping the file private. Within a value use `$$` for a literal dollar sign and `\\` for a literal backslash. [Compose environment-file syntax](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)

If you distribute the images through GHCR, omit `--local-images` and pass `--namespace GITHUB_OWNER --tag VERSION` on first configuration. The wizard pulls the images for the selected role. For a source checkout, follow the [build instructions](#build-from-source).

## Download routing

**Direct.** The worker uses a dedicated Docker bridge named `quentin-downloads`. The start command creates it if needed. Peers can see the machine's normal public address.

**VPN.** Start a dedicated Gluetun gateway on the **worker's Docker Engine** using your provider's instructions. Configure a provider that supports P2P, keep Gluetun's firewall enabled and leave outbound-network exceptions empty unless your deployment independently requires and verifies one. Ensure the container's health check reports `healthy`. Select **vpn** in the wizard and enter its Docker container name and tunnel interface, usually `tun0`. Keep the gateway's provider credentials outside this repository. [Gluetun provider guides](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers) · [Gluetun firewall configuration](https://github.com/qdm12/gluetun-wiki/blob/main/setup/options/firewall.md)

Each download shares the selected healthy gateway's network namespace and binds libtorrent to its tunnel IPv4. If the gateway is unavailable, the queue waits. If its identity, health or tunnel address changes during a download, Quentin stops that child and retries in a fresh container when the gateway is healthy. Partial pieces stay in the job workspace and are rechecked. Gluetun's firewall enforces routing between health checks. Test your own gateway and kill switch before using it. FFmpeg containers always have networking disabled.

## Two machines

1. Extract the source and load the matching image archive on each host. On the media host, run `python3 setup.py --role worker --local-images --start`. Use the real library path on that machine. Note the resulting `SOCKET_DIR`. With defaults it is `~/.local/share/quentin/run` for the worker operator. Confirm that `submit.sock` exists there.
2. On the chat host, run `python3 setup.py --role chat --local-images` and supply the model and messenger settings. Give both hosts the same ordered subtitle settings. Each machine has its own `.env`.
3. Connect the two Unix sockets using the restricted SSH key below. Start the chat profile with `python3 setup.py --start` after the relay is listening.

Both hosts need OpenSSH and `socat` for this relay. Only the worker host needs an SSH server. The examples below assume the worker operator's Linux account is named `media`, its host is `media.example.net`, the runtime directory uses the default on each host, and `socat` is installed at `/usr/bin/socat`. Substitute your actual values.

On the **chat host**, create a dedicated key. A supervised relay needs a non-interactive credential. An encrypted private key requires an available SSH agent.

```sh
mkdir -p -m 700 ~/.ssh
ssh-keygen -t ed25519 -f ~/.ssh/quentin_broker -C quentin-broker
```

On the **worker host**, add the public key to the **broker socket owner's** `~/.ssh/authorized_keys`. Keep the complete entry on one line. Replace the sample public key with the contents of the new `.pub` file and use the worker socket's actual absolute path. Use a simple socket path without shell metacharacters.

```text
restrict,command="/usr/bin/socat STDIO UNIX-CONNECT:/home/media/.local/share/quentin/run/submit.sock" ssh-ed25519 PUBLIC_KEY_HERE quentin-broker
```

The `restrict` option disables forwarding, PTY allocation and user startup commands for this key. The forced command connects standard input/output to the broker socket for each request. The key stays on the chat host, outside the agent container. [OpenSSH authorized-key restrictions](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT)

Verify the worker's Ed25519 **host key** over a trusted channel, for example at its local console. Copy the verified public key from `/etc/ssh/ssh_host_ed25519_key.pub` into a separate `~/.ssh/quentin_known_hosts` file on the **chat host**, using this alias:

```text
quentin-broker-host ssh-ed25519 VERIFIED_HOST_PUBLIC_KEY_HERE
```

Add this entry to the chat operator's `~/.ssh/config`:

```sshconfig
Host quentin-broker
    HostName media.example.net
    User media
    IdentityFile ~/.ssh/quentin_broker
    IdentitiesOnly yes
    BatchMode yes
    RequestTTY no
    ClearAllForwardings yes
    HostKeyAlias quentin-broker-host
    UserKnownHostsFile ~/.ssh/quentin_known_hosts
    StrictHostKeyChecking yes
    ConnectTimeout 10
```

Start the private listener as the same **chat operator** used for setup. Set the path below to that machine's `SOCKET_DIR`. The command runs in the foreground and creates one restricted SSH connection per accepted socket client.

```sh
socat "UNIX-LISTEN:$HOME/.local/share/quentin/run/submit.sock,fork,mode=0600" 'EXEC:/usr/bin/ssh -T quentin-broker'
```

For unattended use on systemd, save the following as `~/.config/systemd/user/quentin-broker-relay.service`, adjusting the socket path if needed. Run this service in place of the foreground listener. The conditional pre-start check refuses to replace an existing socket, including a live listener. After an unclean shutdown, verify that no process listens on the old socket before removing it.

```ini
[Unit]
Description=Quentin private broker socket relay

[Service]
Type=simple
UMask=0077
ExecStartPre=/usr/bin/test ! -e %h/.local/share/quentin/run/submit.sock
ExecStart=/usr/bin/socat UNIX-LISTEN:%h/.local/share/quentin/run/submit.sock,fork,mode=0600 "EXEC:/usr/bin/ssh -T quentin-broker"
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now quentin-broker-relay
python3 setup.py --start
```

If your distribution stops user services on logout, have the machine administrator enable lingering for the chat operator.

## Build from source

Run these commands from the repository root on the host that needs the corresponding role. For a one-host installation, build both groups.

```sh
# Worker
docker build -t quentin-download:local protection_container/download
docker build -f protection_container/Dockerfile.media -t quentin-media:local .
docker build -f protection_container/Dockerfile.service -t quentin-service:local .

# Chat
docker build -f agent/Dockerfile -t quentin-agent:local .
docker build -f chat/Dockerfile --build-arg AGENT_IMAGE=quentin-agent:local -t quentin-chat:local .
```

On first configuration, use `python3 setup.py --local-images --start` and choose the services built on that host. For a separate chat host, configure with `--role chat --local-images`, connect the relay and then use `--start` alone.

To package the corresponding Debian multimedia sources for a release, run `scripts/media-sources.sh quentin-media-sources.tar.gz MEDIA_IMAGE DOWNLOAD_IMAGE` against the exact built images for that platform. It requires Docker, Python 3, curl and access to Debian Snapshot. The archive includes the FFmpeg, x264 and libtorrent source packages, Debian packaging files, FFmpeg build configuration, their copyright notices and package inventories for both images. It verifies source file hashes against the Debian source descriptors and prints the final archive's SHA-256. Other dependencies retain their own notices and licenses.

## Check the installation

DM Quentin a film title whose torrent you can distribute. An accepted request has a job ID. `published` means the worker wrote the verified film to the library. With Jellyfin integration, `indexed` means Jellyfin returned the expected item path. A Plex installation can scan the exported folder; Quentin reports its filesystem publication.

From the configured worker checkout:

```sh
docker compose ps
docker compose logs --tail 50 worker
docker compose exec worker python -m protection_container.worker status JOB_ID
docker compose exec worker python -m protection_container.worker retry JOB_ID
```

Use `retry` for a failed job after correcting its cause. Successful publication removes the job's private scratch. Failed jobs and their scratch remain available for diagnosis and retry. Plan space for three downloads, one encode and the staged verified copy. Individual inputs are capped at 10 GiB and encoded movies at 8 GiB. Put the private runtime directory on a dedicated, quota-limited filesystem if the host needs an absolute bound on total scratch space.

Run local contract tests with `python3 -B -m unittest discover -s tests`. To test the actual downloaded and transcoded output without entering a public swarm, build the local download and media images, install host FFmpeg/ffprobe and run the following against a dedicated test Docker context. The script creates an internal-only network and a generated audiovisual fixture, verifies publication and retains its output in a fresh directory beneath the supplied Docker-shared path.

```sh
python3 -B tests/offline_worker_smoke.py --context CONTEXT --scratch DOCKER_SHARED_DIRECTORY
```
