"""One disposable, unprivileged BitTorrent job. Read a bounded JSON request from stdin."""
import argparse
import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
from urllib.parse import parse_qsl, urlsplit

import libtorrent as lt


MAX_METADATA = 4 * 1024**2
MAX_VIDEO = 10 * 1024**3
MAX_ADJUNCTS = 16 * 1024**2
RESERVE = 1024**3
VIDEO = {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".ts", ".m2ts", ".mpg", ".mpeg"}
ADJUNCT = {".srt", ".vtt", ".ass", ".ssa", ".nfo", ".txt", ".jpg", ".jpeg", ".png", ".sub", ".idx"}

MAX_SUBTITLE = 256 * 1024
TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
)
SUBTITLE_ALIASES = {
    "en": {"en", "eng", "english"},
    "pl": {"pl", "pol", "polish", "polski"},
    "de": {"de", "deu", "ger", "german", "deutsch"},
    "es": {"es", "spa", "spanish", "español"},
    "fr": {"fr", "fra", "fre", "french", "français"},
    "it": {"it", "ita", "italian"},
    "nl": {"nl", "nld", "dut", "dutch"},
    "pt": {"pt", "por", "portuguese"},
}


def check_component(name):
    if isinstance(name, bytes):
        name = name.decode("utf-8")
    if (
        not isinstance(name, str) or not name
        or name in {".", ".."}
        or len(name.encode("utf-8")) > 255
        or any(char in "/\\:" or unicodedata.category(char) in {"Cc", "Cf"} for char in name)
    ):
        raise ValueError("unsafe path component in torrent")


def check_attributes(entry):
    if not isinstance(entry, dict):
        raise ValueError("invalid file entry")
    if b"symlink path" in entry or b"l" in entry.get(b"attr", b"") or b"x" in entry.get(b"attr", b""):
        raise ValueError("symlink or executable in torrent")


def check_file_tree(tree, depth=0):
    if not isinstance(tree, dict) or not tree or depth > 12:
        raise ValueError("invalid v2 file tree")
    for name, child in tree.items():
        if name:
            check_component(name)
            check_file_tree(child, depth + 1)
        else:
            check_attributes(child)


def check_raw_paths(info):
    # libtorrent can sanitize metadata paths. Check the original names as well.
    check_component(info[b"name"])
    if b"name.utf-8" in info:
        check_component(info[b"name.utf-8"])
    check_attributes(info)
    for entry in info.get(b"files", []):
        check_attributes(entry)
        for path in (entry[b"path"], entry.get(b"path.utf-8", entry[b"path"])):
            if not isinstance(path, list) or not 1 <= len(path) <= 12:
                raise ValueError("invalid v1 torrent path")
            for name in path:
                check_component(name)
    if b"file tree" in info:
        check_file_tree(info[b"file tree"])


def select_video(torrent):
    storage = torrent.files()
    if not 1 <= storage.num_files() <= 100:
        raise ValueError("torrent has too many files")
    if storage.total_size() > MAX_VIDEO + MAX_ADJUNCTS + 32 * 1024**2:
        raise ValueError("torrent exceeds storage limit")
    videos, paths, directories = [], set(), set()
    adjunct_bytes = 0
    for index in range(storage.num_files()):
        path = storage.file_path(index)
        for component in path.split("/"):
            check_component(component)
        key = Path(unicodedata.normalize("NFC", path).casefold())
        if key in paths or key in directories or any(parent in paths for parent in key.parents):
            raise ValueError("ambiguous torrent path")
        paths.add(key)
        directories.update(key.parents)
        flags = storage.file_flags(index)
        if flags & (lt.file_storage.flag_symlink | lt.file_storage.flag_executable):
            raise ValueError("symlink or executable in torrent")
        if flags & lt.file_storage.flag_pad_file:
            continue
        size = storage.file_size(index)
        suffix = Path(path).suffix.lower()
        if suffix in VIDEO:
            videos.append((index, path, size))
        elif suffix in ADJUNCT:
            adjunct_bytes += size
        else:
            raise ValueError("torrent contains an unsupported file or archive")
    if not videos:
        raise ValueError("torrent must contain a video")
    if len(videos) != 1:
        main_index, main_path, main_size = max(videos, key=lambda v: v[2])
        other_bytes = sum(size for _, _, size in videos) - main_size
        if not (other_bytes <= 32 * 1024**2 and main_size >= 512 * 1024**2):
            raise ValueError("torrent must contain exactly one video")
        videos = [(main_index, main_path, main_size)]
    if not 0 < videos[0][2] <= MAX_VIDEO or adjunct_bytes > MAX_ADJUNCTS:
        raise ValueError("torrent exceeds the video or adjunct size limit")
    return videos[0]


def parse_languages(value):
    languages = list(dict.fromkeys(value.lower().split(","))) if value else []
    if len(languages) > 8 or any(not re.fullmatch(r"[a-z]{2}", lang) for lang in languages):
        raise ValueError("use up to eight comma-separated two-letter language codes")
    return languages


def select_subtitles(torrent, languages):
    files = torrent.files()
    candidates = {}
    for index in range(files.num_files()):
        path = Path(files.file_path(index))
        size = files.file_size(index)
        if path.suffix.lower() != ".srt" or not 0 < size <= MAX_SUBTITLE:
            continue
        if files.file_flags(index) & lt.file_storage.flag_pad_file:
            continue
        # Ignore the film's root directory; language labels belong to a sidecar.
        label = " ".join(path.parts[1:-1] + (path.stem,))
        tokens = set(re.findall(r"[^\W_]+", label.casefold()))
        matches = [lang for lang in languages if tokens & SUBTITLE_ALIASES.get(lang, {lang})]
        if len(matches) == 1:
            candidates.setdefault(matches[0], []).append((path.as_posix(), index, size))
    return {lang: min(candidates[lang]) for lang in languages if lang in candidates}


def magnet_hash(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 8192:
        raise ValueError("invalid magnet length")
    parts = urlsplit(value)
    if parts.scheme != "magnet" or parts.netloc or parts.path or parts.fragment:
        raise ValueError("expected a magnet URI")
    # Extract the identity only. Never pass request-provided tracker, peer, or
    # alternate-source endpoints to the network session.
    query = parse_qsl(parts.query, max_num_fields=100)
    hashes = [v for k, v in query if k == "xt" and v.lower().startswith("urn:btih:")]
    if len(hashes) != 1:
        raise ValueError("magnet requires one v1 BitTorrent info hash")
    digest = hashes[0][9:]
    if re.fullmatch(r"[A-Fa-f0-9]{40}", digest):
        return digest.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", digest):
        return base64.b32decode(digest, casefold=True).hex()
    raise ValueError("invalid magnet info hash")


def load_request(stream):
    limit = (MAX_METADATA * 4 + 2) // 3 + 4096
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("request exceeds size limit")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("request must be an object")
    if set(obj) == {"magnet"}:
        return magnet_hash(obj["magnet"]), None
    if set(obj) != {"torrent", "info_hash"} or not isinstance(obj["torrent"], str):
        raise ValueError("supply magnet or base64 torrent with info_hash")
    if not isinstance(obj["info_hash"], str) or not re.fullmatch(r"[0-9a-f]{40}", obj["info_hash"]):
        raise ValueError("invalid v1 info_hash")
    data = base64.b64decode(obj["torrent"], validate=True)
    if not 0 < len(data) <= MAX_METADATA:
        raise ValueError("invalid torrent metadata size")
    return obj["info_hash"], data


def parse_torrent(data):
    return lt.torrent_info(data, {
        "max_buffer_size": MAX_METADATA,
        "max_pieces": 300000,
        "max_decode_depth": 32,
        "max_decode_tokens": 20000,
    })


def confined_session(bind_address):
    settings = {
        "listen_interfaces": "0.0.0.0:0",
        "enable_dht": True, "enable_lsd": False, "enable_natpmp": False, "enable_upnp": False,
        "validate_https_trackers": True, "ssrf_mitigation": True, "allow_idna": False,
        "announce_to_all_trackers": True, "announce_to_all_tiers": True,
        "seeding_outgoing_connections": False, "connections_limit": 50,
        "upload_rate_limit": 128 * 1024, "max_metadata_size": MAX_METADATA,
        "alert_mask": lt.alert.category_t.storage_notification | lt.alert.category_t.error_notification,
    }
    if bind_address:
        address = str(ipaddress.IPv4Address(bind_address))
        settings.update(listen_interfaces=address + ":0", outgoing_interfaces=address)
    session = lt.session(settings)
    # PEX, DHT and tracker answers can advertise arbitrary peers. This worker
    # listens on IPv4 and peers only with public destinations.
    blocked = lt.ip_filter()
    for network in ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
                    "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
                    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
                    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "::/0"):
        subnet = ipaddress.ip_network(network)
        blocked.add_rule(str(subnet.network_address), str(subnet.broadcast_address), 1)
    session.set_ip_filter(blocked)
    return session


def job_params(scratch):
    params = lt.add_torrent_params()
    params.flags = (lt.torrent_flags.apply_ip_filter | lt.torrent_flags.override_trackers
                    | lt.torrent_flags.override_web_seeds | lt.torrent_flags.disable_lsd)
    params.save_path = str(scratch)
    params.trackers = list(TRACKERS)
    params.tracker_tiers = list(range(len(TRACKERS)))
    return params


def resolve_metadata(expected, scratch, bind_address):
    session = confined_session(bind_address)
    params = job_params(scratch)
    params.info_hashes = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + expected).info_hashes
    params.flags |= lt.torrent_flags.upload_mode
    handle = session.add_torrent(params)
    try:
        deadline = time.monotonic() + 180
        while not handle.status().has_metadata:
            if time.monotonic() >= deadline:
                raise TimeoutError("metadata unavailable after three minutes")
            time.sleep(0.25)
        handle.pause()
        if handle.status().total_payload_download:
            raise RuntimeError("metadata-only session received a payload")
        return bytes(handle.torrent_file().info_section())
    finally:
        session.pause()
        session.remove_torrent(handle)


def prepare_torrent(expected, raw, cache, bind_address):
    if raw is not None:
        blob = bytes(parse_torrent(raw).info_section())
    elif cache.exists():
        blob = cache.read_bytes()
    else:
        with tempfile.TemporaryDirectory() as metadata_dir:
            blob = resolve_metadata(expected, Path(metadata_dir), bind_address)
    if not 0 < len(blob) <= MAX_METADATA or hashlib.sha1(blob).hexdigest() != expected:
        raise ValueError("torrent info hash mismatch")
    # Keep only the exact, hash-verified info dictionary. In particular,
    # discard web seeds, custom trackers and bootstrap nodes from the upload.
    torrent = parse_torrent(b"d4:info" + blob + b"e")
    if not torrent.info_hashes().has_v1():
        raise ValueError("the worker requires v1 or hybrid torrent metadata")
    info = lt.bdecode(blob)
    check_raw_paths(info)
    if torrent.is_i2p() or torrent.ssl_cert() or info.get(b"private"):
        raise ValueError("only public BitTorrent swarms are supported")
    if torrent.piece_length() > 16 * 1024**2:
        raise ValueError("torrent pieces exceed the worker limit")
    if not cache.exists():
        temporary = cache.with_suffix(".tmp")
        temporary.write_bytes(blob)
        temporary.replace(cache)
    return torrent


def fetch(torrent, wanted, scratch, bind_address):
    session = confined_session(bind_address)
    params = job_params(scratch)
    params.ti = torrent
    priorities = [0] * torrent.num_files()
    for index in wanted:
        priorities[index] = 4
    params.file_priorities = priorities
    handle = session.add_torrent(params)
    started = progress_at = time.monotonic()
    previous = -1
    try:
        while True:
            status = handle.status()
            if status.errc.value():
                raise RuntimeError("torrent failed: " + status.errc.message())
            if status.is_finished:
                progress = handle.file_progress(lt.torrent_handle.piece_granularity)
                if all(progress[i] == size for i, size in wanted.items()):
                    break
            now = time.monotonic()
            if status.total_wanted_done != previous:
                progress_at, previous = now, status.total_wanted_done
            if now - progress_at > 1800 or now - started > 24 * 3600:
                raise TimeoutError("download stalled or exceeded the time limit")
            session.pop_alerts()
            time.sleep(1)
        handle.pause()
        handle.flush_cache()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            session.wait_for_alert(1000)
            for alert in session.pop_alerts():
                if isinstance(alert, lt.file_error_alert):
                    raise OSError("torrent disk error")
                if isinstance(alert, lt.cache_flushed_alert) and alert.handle == handle:
                    return
        raise TimeoutError("torrent disk flush was not confirmed")
    finally:
        session.pause()
        session.remove_torrent(handle)


def verified_file(scratch, name, size):
    path = scratch / name
    data = path.lstat()
    if (path.resolve(strict=True) != scratch / name or not stat.S_ISREG(data.st_mode)
            or data.st_nlink != 1 or data.st_size != size):
        raise ValueError("downloaded file failed path or size verification")
    return path


def plain_subtitle(source):
    try:
        text = source.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if any(unicodedata.category(char) in {"Cc", "Cf"} and char not in "\r\n\t" for char in text):
        return None
    clock = r"[0-9]{2,}:[0-5][0-9]:[0-5][0-9][,.][0-9]{3}"
    timing = re.compile(rf"({clock})[ \t]+-->[ \t]+({clock})")
    result = []
    for cue in re.split(r"\n(?:[ \t]*\n)+", text.replace("\r\n", "\n").replace("\r", "\n").strip()):
        lines = cue.splitlines()
        if len(lines) < 3 or not re.fullmatch(r"[0-9]+", lines[0].strip()):
            return None
        match = timing.fullmatch(lines[1].strip())
        payload = re.sub(r"</?(?:b|u|i)>", "", "\n".join(lines[2:]), flags=re.IGNORECASE).strip()
        if not match or not payload or any(char in payload for char in "<>{}"):
            return None
        start, stop = (stamp.replace(".", ",") for stamp in match.groups())
        result.append(f"{len(result) + 1}\n{start} --> {stop}\n{payload}")
    return "\n\n".join(result) + "\n"


def ordinary_file(path, limit):
    details = path.lstat()
    if (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1
            or details.st_uid != os.geteuid() or details.st_size > limit):
        raise ValueError("unexpected file in the job workspace")
    return details


def validate_workspace(work, expected):
    scratch = work / (".swarm-" + expected)
    cache = work / (".metadata-" + expected + ".info")
    limits = {cache.name: MAX_METADATA, cache.with_suffix(".tmp").name: MAX_METADATA,
              "result.json": 4096, ".result.tmp": 4096}
    for path in work.iterdir():
        if path == scratch:
            details = path.lstat()
            if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.geteuid():
                raise ValueError("invalid swarm directory")
            continue
        if path.name.startswith("video.") and path.suffix in VIDEO and path.stem == "video":
            ordinary_file(path, MAX_VIDEO)
        elif re.fullmatch(r"subtitle\.[a-z]{2}\.srt", path.name):
            ordinary_file(path, MAX_SUBTITLE)
        elif path.name in limits:
            ordinary_file(path, limits[path.name])
        else:
            raise ValueError("unexpected entry in the dedicated job workspace")
    scratch.mkdir(mode=0o700, exist_ok=True)
    return scratch, cache


def validate_partial(scratch, torrent, expected):
    files = torrent.files()
    allowed = {files.file_path(i): files.file_size(i) for i in range(files.num_files())}
    allowed[f".{expected}.parts"] = MAX_VIDEO
    parents = {str(parent) for name in allowed for parent in Path(name).parents}
    allocated = 0
    for root, dirs, names in os.walk(scratch, followlinks=False):
        for name in dirs + names:
            path = Path(root) / name
            key = path.relative_to(scratch).as_posix()
            if name in dirs:
                details = path.lstat()
                if not stat.S_ISDIR(details.st_mode) or key not in parents or details.st_uid != os.geteuid():
                    raise ValueError("unexpected directory in retained partial download")
            elif key in allowed:
                allocated += ordinary_file(path, allowed[key]).st_blocks * 512
            else:
                raise ValueError("unexpected file in retained partial download")
    return allocated


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=Path("/work"), help="dedicated per-job workspace")
    parser.add_argument("--languages", default="en", type=parse_languages, help="ordered language codes")
    parser.add_argument("--bind-address", help="optional IPv4 address in a VPN-only network namespace")
    args = parser.parse_args()
    expected, raw = load_request(sys.stdin.buffer)
    if args.work.is_symlink() or not args.work.is_dir():
        raise ValueError("work directory must be a real per-job directory")
    work = args.work.resolve(strict=True)
    scratch, cache = validate_workspace(work, expected)
    torrent = prepare_torrent(expected, raw, cache, args.bind_address)
    index, name, size = select_video(torrent)
    subs = select_subtitles(torrent, args.languages)
    wanted = {index: size}
    wanted.update({i: n for _, i, n in subs.values()})
    target = "video" + Path(name).suffix.lower()
    # Recover an interruption between moving the video and committing its result.
    # libtorrent hashes the retained data before requesting missing pieces.
    allocated = validate_partial(scratch, torrent, expected)
    (work / "result.json").unlink(missing_ok=True)
    if (work / target).exists():
        old = scratch / name
        if old.exists():
            raise ValueError("two possible copies of the primary video in workspace")
        old.parent.mkdir(parents=True, exist_ok=True)
        (work / target).rename(old)
        allocated += old.stat().st_blocks * 512
    if shutil.disk_usage(work).free < max(0, sum(wanted.values()) - allocated) + RESERVE:
        raise OSError("insufficient scratch space")
    fetch(torrent, wanted, scratch, args.bind_address)
    video = verified_file(scratch, name, size)
    # Any sidecars left after an interrupted finalization were validated above.
    for stale in work.glob("subtitle.*.srt"):
        stale.unlink()
    sidecars = {}
    for lang, (sub_name, _, sub_size) in subs.items():
        text = plain_subtitle(verified_file(scratch, sub_name, sub_size))
        if text is not None and len(text.encode("utf-8")) <= MAX_SUBTITLE:
            sidecars[lang] = f"subtitle.{lang}.srt"
            (work / sidecars[lang]).write_text(text, encoding="utf-8")
    video.rename(work / target)
    result = {"ok": True, "info_hash": expected, "video": target, "subtitles": sidecars}
    temporary = work / ".result.tmp"
    temporary.write_text(json.dumps(result), encoding="utf-8")
    temporary.replace(work / "result.json")
    shutil.rmtree(scratch)
    cache.unlink()
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        run()
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        print(json.dumps({"ok": False, "error": str(error)[:250]}), file=sys.stderr)
        raise SystemExit(1)
