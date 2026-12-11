#!/usr/bin/env python3
"""Configure Quentin on one Linux host. Pass --start to launch the saved setup."""

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import secrets
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
ROLES = {"all": ("worker", "chat"), "worker": ("worker",), "chat": ("chat",)}
TAG = r"[0-9]+\.[0-9]+\.[0-9]+"
OWNER = r"[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?"
MESSENGER_FIELDS = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_ALLOWED_USERS",
                    "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USERS")


def prompt(label, default=None, *, choices=(), secret=False, optional=False):
    suffix = " (" + "/".join(choices) + ")" if choices else ""
    if default is not None:
        suffix += f" [{default}]"
    while True:
        reader = getpass.getpass if secret else input
        value = reader(label + suffix + ": ")
        value = value if secret else value.strip()
        value = value or default or ""
        if (value or optional) and (not choices or value in choices) and all(32 <= ord(ch) != 127 for ch in value):
            return value
        print("Enter one of the displayed choices." if choices else "Enter a single-line value.")


def checked(value, pattern, message):
    if not re.fullmatch(pattern, value):
        raise ValueError(message)
    return value


def host_path(value):
    path = Path(value).expanduser()
    if not path.is_absolute() or any(ch in str(path) for ch in ',:"\n\r'):
        raise ValueError("Choose an absolute host path without commas, colons, quotes or line breaks")
    return path.resolve()


def endpoint(value):
    url = urlsplit(value)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username
            or url.password or url.query or url.fragment):
        raise ValueError("Enter an HTTP(S) base URL without credentials, query or fragment")
    if url.hostname in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Use a hostname reachable inside Docker, such as host.docker.internal")
    return value.rstrip("/")


def ids(value, pattern):
    values = list(dict.fromkeys(item.strip() for item in value.split(",")))
    for item in values:
        checked(item, pattern, "Invalid allowlist ID")
    return ",".join(values)


def git_output(*args):
    if not shutil.which("git"):
        return ""
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def images(args, profiles):
    prefix, tag = "quentin-", "local"
    if not args.local_images:
        remote = git_output("remote", "get-url", "origin")
        owner = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+)/[^/]+", remote)
        namespace = args.namespace or (owner[1].lower() if owner else prompt("GitHub release owner").lower())
        checked(namespace, OWNER, "Invalid GitHub namespace")
        exact = git_output("describe", "--tags", "--exact-match", "HEAD").removeprefix("v")
        tag = args.tag or prompt("Published image version", exact if re.fullmatch(TAG, exact) else "0.1.0")
        checked(tag, TAG, "Use a numeric release tag such as 0.1.0")
        prefix = "ghcr.io/" + namespace + "/quentin-"
    parts = (["download", "media", "service"] if "worker" in profiles else [])
    if "chat" in profiles:
        parts.append("chat")
    return {f"{part.upper()}_IMAGE": f"{prefix}{part}:{tag}" for part in parts}


def user_configuration(args):
    role = args.role or prompt("Services to run on this host", "all", choices=tuple(ROLES))
    profiles = ROLES[role]
    base = host_path(prompt("Private runtime directory", str(Path.home() / ".local/share/quentin")))
    cfg = {"QUENTIN_ROLE": role, "COMPOSE_PROFILES": ",".join(profiles),
           "RUN_UID": str(os.getuid()), "RUN_GID": str(os.getgid()), "SOCKET_DIR": str(base / "run")}
    cfg.update(images(args, profiles))
    langs = ids(prompt("Subtitle language codes in preference order", "en").lower(), r"[a-z]{2}")
    if len(langs.split(",")) > 8:
        raise ValueError("Choose up to eight subtitle languages")
    cfg["SUBTITLE_LANGUAGES"] = langs
    if "worker" in profiles:
        library = host_path(prompt("Movie library directory on this host"))
        if library == Path("/") or base.is_relative_to(library) or library.is_relative_to(base):
            raise ValueError("Use separate, non-nested runtime and movie library directories")
        cfg.update(QUENTIN_STATE=str(base / "state"), MOVIE_LIBRARY=str(library),
                   DOWNLOAD_NETWORK="", DOWNLOAD_VPN_CONTAINER="")
        if prompt("Download connection", choices=("direct", "vpn")) == "direct":
            cfg["DOWNLOAD_NETWORK"] = "quentin-downloads"
        else:
            cfg["DOWNLOAD_VPN_CONTAINER"] = checked(prompt("Gluetun container name", "gluetun"),
                r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", "Invalid container name")
            cfg["DOWNLOAD_VPN_INTERFACE"] = checked(prompt("VPN tunnel interface inside Gluetun", "tun0"),
                r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", "Invalid tunnel interface name")
        url = prompt("Jellyfin URL reachable from Docker (Enter for folder-only export)", optional=True)
        if url:
            cfg.update(JELLYFIN_URL=endpoint(url), JELLYFIN_API_KEY=prompt("Jellyfin API key", secret=True))
            path = prompt("Movie directory as seen by Jellyfin", str(library))
            if not Path(path).is_absolute():
                raise ValueError("Jellyfin requires an absolute server-side movie directory")
            cfg["JELLYFIN_LIBRARY_PATH"] = path
    if "chat" in profiles:
        cfg["CHAT_STATE"] = str(base / "chat")
        cfg["QUENTIN_MODEL_BASE_URL"] = endpoint(prompt("OpenAI-compatible model URL",
                                                         "http://host.docker.internal:11434/v1"))
        cfg["QUENTIN_MODEL"] = prompt("Model ID reported by the provider")
        cfg["QUENTIN_MODEL_API_KEY"] = prompt("Model API key (Enter if unused)", secret=True, optional=True)
        messenger = prompt("Private messenger", choices=("slack", "telegram", "both"))
        if messenger in {"slack", "both"}:
            cfg["SLACK_BOT_TOKEN"] = prompt("Slack bot token (xoxb-...)", secret=True)
            cfg["SLACK_APP_TOKEN"] = prompt("Slack app token (xapp-...)", secret=True)
            cfg["SLACK_ALLOWED_USERS"] = ids(prompt("Allowed Slack member IDs, comma-separated"), r"[UW][A-Z0-9]{1,39}")
        if messenger in {"telegram", "both"}:
            cfg["TELEGRAM_BOT_TOKEN"] = prompt("Telegram bot token", secret=True)
            cfg["TELEGRAM_ALLOWED_USERS"] = ids(prompt("Allowed Telegram user IDs, comma-separated"), r"[1-9][0-9]{0,19}")
    return cfg


def runtime_dirs(cfg):
    names = ("SOCKET_DIR", "QUENTIN_STATE", "CHAT_STATE")
    for path in [Path(cfg["SOCKET_DIR"]).parent, *(Path(cfg[name]) for name in names if name in cfg)]:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError(f"Choose an operator-owned private directory (mode 0700): {path}")
    probe = Path(cfg["SOCKET_DIR"]) / (".q" + secrets.token_hex(4))
    with socket.socket(socket.AF_UNIX) as local:
        try:
            local.bind(str(probe))
        except OSError as exc:
            raise ValueError("Choose a short native Linux runtime path that supports Unix sockets") from exc
        probe.unlink()
    if "MOVIE_LIBRARY" in cfg:
        library = Path(cfg["MOVIE_LIBRARY"])
        library.mkdir(mode=0o755, parents=True, exist_ok=True)
        if not library.is_dir() or not os.access(library, os.W_OK | os.X_OK):
            raise ValueError("The operator needs write access to the movie library")


def write_env(path, config):
    # Publish a complete file exclusively. A concurrent setup cannot overwrite existing credentials.
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, prefix=".env.setup-", encoding="utf-8") as file:
        tmp = Path(file.name)
        try:
            for name, value in config.items():
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                    raise ValueError("Configuration values must be single-line text")
                quoted = json.dumps(value, ensure_ascii=False).replace("$", "$$")
                file.write(f"{name}={quoted}\n")
            file.flush()
            os.fsync(file.fileno())
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def read_env(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(".env must be an operator-owned regular file with permissions 0600")
    result = {}
    for line in path.read_text().splitlines():
        if not line or line.lstrip().startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            raise ValueError("Invalid line in .env")
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("Keep the wizard's double-quoted .env format") from None
        if not isinstance(value, str):
            raise ValueError("Expected a double-quoted string in .env")
        result[name] = value.replace("$$", "$")
    return result


def docker_environment(cfg, socket):
    env = os.environ.copy()
    # Ignore ambient Compose overrides and credentials for disabled integrations.
    for name in tuple(env):
        if (name in cfg or name in MESSENGER_FIELDS or name.startswith(("COMPOSE_", "JELLYFIN_", "QUENTIN_"))
                or name in {"DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
                            "DOWNLOAD_NETWORK", "DOWNLOAD_VPN_CONTAINER", "DOWNLOAD_VPN_INTERFACE"}):
            env.pop(name)
    env["DOCKER_HOST"] = "unix://" + str(socket)
    return env


def engine(socket, cfg):
    if sys.platform != "linux" or os.getuid() == 0 or os.getgid() == 0:
        raise ValueError("Run as a non-root operator on a Linux host with local Docker access")
    if not shutil.which("docker"):
        raise ValueError("Install Docker Engine and its Compose plugin")
    if not socket.is_socket() or not os.access(socket, os.R_OK | os.W_OK):
        raise ValueError("The operator needs read/write access to the local Docker daemon socket")
    env = docker_environment(cfg, socket)
    info = subprocess.run(["docker", "info", "--format", "{{json .SecurityOptions}}"], env=env, capture_output=True)
    if info.returncode:
        raise ValueError("Could not reach Docker Engine on the specified Unix socket")
    if any(b"rootless" in option or b"userns" in option for option in info.stdout.split(b",")):
        raise ValueError("This Compose configuration requires rootful Docker without user namespace remapping")
    if subprocess.run(["docker", "compose", "version"], env=env, capture_output=True).returncode:
        raise ValueError("Install the Docker Compose CLI plugin")
    return env


def start(cfg, env):
    role = cfg["QUENTIN_ROLE"]
    if cfg.get("RUN_UID") != str(os.getuid()) or cfg.get("RUN_GID") != str(os.getgid()):
        raise ValueError("Start this installation as the operator who created .env")
    profiles = ROLES[role]
    compose = ["docker", "compose", "--env-file", str(ENV_FILE), "-f", str(ROOT / "compose.yaml")]
    for profile in profiles:
        compose += ["--profile", profile]
    if subprocess.run(compose + ["config", "--quiet"], env=env, capture_output=True).returncode:
        raise ValueError("Compose configuration validation failed; check the local .env")
    parts = ["SERVICE", "MEDIA", "DOWNLOAD"] if "worker" in profiles else []
    if "chat" in profiles:
        parts.append("CHAT")
    for part in parts:
        name = cfg[part + "_IMAGE"]
        if re.fullmatch(rf"ghcr\.io/{OWNER}/quentin-{part.lower()}:{TAG}", name):
            subprocess.run(["docker", "pull", name], env=env, check=True)
        elif name == f"quentin-{part.lower()}:local":
            if subprocess.run(["docker", "image", "inspect", name], env=env, capture_output=True).returncode:
                raise ValueError(f"Build the missing image {name} using docs/setup.md")
        else:
            raise ValueError("Invalid image reference in .env")
    if "worker" in profiles and cfg.get("DOWNLOAD_NETWORK"):
        network = cfg["DOWNLOAD_NETWORK"]
        if network != "quentin-downloads" or cfg.get("DOWNLOAD_VPN_CONTAINER"):
            raise ValueError("Invalid direct network configuration")
        existing = subprocess.run(["docker", "network", "inspect", network], env=env, capture_output=True)
        if existing.returncode:
            subprocess.run(["docker", "network", "create", "--driver", "bridge", network], env=env, check=True)
        else:
            props = json.loads(existing.stdout)[0]
            if props["Driver"] != "bridge" or props["Internal"]:
                raise ValueError("The existing quentin-downloads network must be an outbound bridge")
    if role == "chat" and not (Path(cfg["SOCKET_DIR"]) / "submit.sock").is_socket():
        raise ValueError("Start the private SSH socket relay using docs/setup.md before the chat service")
    subprocess.run(compose + ["up", "-d", "--pull", "never"], env=env, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=tuple(ROLES))
    parser.add_argument("--local-images", action="store_true", help="use locally built image tags")
    parser.add_argument("--namespace", help="GitHub package owner (default: origin owner)")
    parser.add_argument("--tag", help="published numeric image version, e.g. 0.1.0")
    parser.add_argument("--docker-socket", type=Path, help="local Docker Engine socket; default /var/run/docker.sock")
    parser.add_argument("--start", action="store_true", help="pull or check images and start configured services")
    args = parser.parse_args()
    if args.local_images and (args.tag or args.namespace):
        parser.error("--local-images cannot be combined with registry options")
    if ENV_FILE.exists() or ENV_FILE.is_symlink():
        if not args.start:
            raise ValueError(".env already exists. Use --start to launch it or edit your existing configuration.")
        if args.role or args.local_images or args.namespace or args.tag or args.docker_socket:
            raise ValueError("Use --start alone to launch the settings already saved in .env")
        cfg = read_env(ENV_FILE)
        socket = Path(cfg["DOCKER_SOCKET"])
        env = engine(socket, cfg)
        if cfg["DOCKER_GID"] != str(socket.stat().st_gid):
            raise ValueError("The Docker socket group changed; update DOCKER_GID in .env")
        runtime_dirs(cfg)
    else:
        socket = (args.docker_socket or Path("/var/run/docker.sock")).resolve()
        env = engine(socket, {})
        cfg = user_configuration(args)
        cfg.update(DOCKER_SOCKET=str(socket), DOCKER_GID=str(socket.stat().st_gid))
        runtime_dirs(cfg)
        write_env(ENV_FILE, cfg)
        env = docker_environment(cfg, socket)
        print("Saved .env with permissions 0600.")
    if args.start:
        start(cfg, env)
    elif cfg["QUENTIN_ROLE"] == "chat":
        print("Connect the private socket relay in docs/setup.md, then run python3 setup.py --start.")
    else:
        print("Run python3 setup.py --start to launch the configured services.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Setup stopped: {error}")
