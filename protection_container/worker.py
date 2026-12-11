"""Run Quentin's single-host queue worker. Only the operator runs this process."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import unicodedata

from . import media
from .queue import HASH, Queue, movie_title

LOG = logging.getLogger("quentin.worker")
GIB = 1024**3
DOWNLOAD_LIMIT = 10 * GIB
MAX_DOWNLOADS = 3
JOB_TIMEOUT = 14 * 24 * 3600
VIDEO_NAME = re.compile(r"video\.(?:mkv|mp4|mov|avi|m4v|ts|m2ts|webm|mpg|mpeg)")
LANGUAGE = re.compile(r"[a-z]{2}")
TIMING = re.compile(r"\d{2,}:([0-5]\d):([0-5]\d),\d{3} --> \d{2,}:([0-5]\d):([0-5]\d),\d{3}")
NETWORK_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


class WaitingForVPN(Exception):
    pass


class WorkerStopping(Exception):
    pass


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Invalid private directory")
    return path


def file_info(path, limit):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
        raise ValueError("Invalid file in job output")
    return info


def subtitle_bytes(path):
    file_info(path, 256 * 1024)
    content = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()
    if any(unicodedata.category(c) in {"Cc", "Cf"} and c not in "\n\t" for c in content):
        raise ValueError("Invalid SRT control character")
    for cue in re.split(r"\n[ \t]*\n+", content):
        lines = cue.splitlines()
        if (len(lines) < 3 or not re.fullmatch(r"[0-9]{1,9}", lines[0])
                or not TIMING.fullmatch(lines[1]) or not any(line.strip() for line in lines[2:])):
            raise ValueError("Invalid SRT cue")
        if any(c in line for line in lines[2:] for c in ("<", ">", "{", "}")):
            raise ValueError("Subtitle contains unsupported markup")
    return (content + "\n").encode()


def inspect_download(work, job_id, languages):
    result_path = work / "result.json"
    file_info(result_path, 8192)
    result = json.loads(result_path.read_bytes())
    if (not isinstance(result, dict) or result.get("ok") is not True or result.get("info_hash") != job_id
            or not isinstance(result.get("video"), str) or not VIDEO_NAME.fullmatch(result["video"])):
        raise ValueError("Invalid downloader result")
    video = work / result["video"]
    file_info(video, DOWNLOAD_LIMIT)
    sidecars = result.get("subtitles")
    if not isinstance(sidecars, dict) or not set(sidecars).issubset(languages):
        raise ValueError("Invalid subtitle languages")
    subtitles = {}
    for language, name in sidecars.items():
        if name != f"subtitle.{language}.srt":
            raise ValueError("Invalid subtitle path")
        subtitles[language] = subtitle_bytes(work / name)
    return video, subtitles


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            checksum.update(chunk)
    return checksum.hexdigest()


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rename_new(source, destination):
    """Atomically publish a whole directory, even if a different writer races us."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        result = libc.renamex_np(os.fsencode(source), os.fsencode(destination), 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1)  # RENAME_NOREPLACE
    else:
        raise RuntimeError("The host lacks a supported atomic no-replace rename")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


class Worker:
    def __init__(self, queue, library, network, vpn_container=None, languages=("en",)):
        self.queue = queue
        self.library = Path(library).expanduser().resolve(strict=True)
        if not self.library.is_dir():
            raise ValueError("MOVIE_LIBRARY must be an existing directory")
        if self.library.is_relative_to(queue.root) or queue.root.is_relative_to(self.library):
            raise ValueError("State and library must be separate, non-nested directories")
        self.vpn = vpn_container or None
        self.vpn_interface = os.getenv("DOWNLOAD_VPN_INTERFACE", "tun0")
        self.network = network or None
        if bool(self.vpn) == bool(self.network):
            raise ValueError("Set exactly one of DOWNLOAD_NETWORK or DOWNLOAD_VPN_CONTAINER")
        if (not NETWORK_NAME.fullmatch(self.network or self.vpn)
                or self.network in {"bridge", "host", "none", "default"}):
            raise ValueError("Select a dedicated Docker network or VPN container")
        if self.vpn and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", self.vpn_interface):
            raise ValueError("Invalid VPN tunnel interface name")
        if not languages or any(not LANGUAGE.fullmatch(lang) for lang in languages):
            raise ValueError("Invalid subtitle language list")
        self.languages = tuple(dict.fromkeys(languages))
        self.installation = hashlib.sha256(os.fsencode(queue.root)).hexdigest()[:20]
        self.download_label = f"org.quentin.protection-container.download={self.installation}"
        self.media_label = f"org.quentin.protection-container.media={self.installation}"
        self.jobs = private_dir(queue.root / "work")
        self.staging = private_dir(self.library / (".quentin-staging-" + self.installation))
        self.uid = os.geteuid() or 65534
        self.gid = os.getegid() or 65534
        self.download_image = os.getenv("DOWNLOAD_IMAGE", "quentin-download:local")
        self.media_image = os.getenv("MEDIA_IMAGE", "quentin-media:local")
        self.stop = threading.Event()

    def vpn_identity(self):
        if not self.vpn:
            return None
        fmt = "{{.Id}} {{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}"
        try:
            outcome = subprocess.run([media.DOCKER, "inspect", "--type", "container", "--format", fmt, self.vpn],
                                     capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        match = re.fullmatch(rb"([0-9a-f]{64}) true healthy\s*", outcome.stdout)
        if outcome.returncode or not match:
            return None
        container_id = match[1].decode()
        try:
            interface = subprocess.run(
                [media.DOCKER, "exec", container_id, "ip", "-4", "addr", "show", "dev", self.vpn_interface],
                capture_output=True, timeout=5,
            )
            addr = re.search(rb"\binet ([0-9.]+)/", interface.stdout)
            if not interface.returncode and addr:
                return container_id, str(ipaddress.IPv4Address(addr[1].decode()))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return None

    def reclaim_containers(self):
        for label in (self.download_label, self.media_label):
            result, output = media.run_bounded([media.DOCKER, "ps", "-aq", "--filter", "label=" + label], 20)
            if result:
                raise RuntimeError("Docker is unavailable for worker recovery")
            for name in output.decode("ascii").split():
                media._remove(name)

    def download(self, job):
        job_id = job["id"]
        work = private_dir(private_dir(self.jobs / job_id) / "download")
        if os.geteuid() == 0:
            os.chown(work, self.uid, self.gid)
        if (work / "result.json").exists():
            inspect_download(work, job_id, self.languages)
            self.queue.transition(job_id, "downloaded")
            return
        identity = self.vpn_identity()
        if self.vpn and not identity:
            raise WaitingForVPN
        connection = "container:" + identity[0] if self.vpn else self.network
        name = f"protection-container-download-{self.installation}-{job_id}"
        command = [
            media.DOCKER, "run", "--rm", "--name", name, "--label", self.download_label,
            "--pull=never", "--network", connection, "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user", f"{self.uid}:{self.gid}",
            "--pids-limit=64", "--cpus=1", "--memory=1g", "--memory-swap=1g",
            "--ulimit", "core=0:0", "--ulimit", f"fsize={DOWNLOAD_LIMIT}:{DOWNLOAD_LIMIT}",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m", "--log-driver=none",
            "--mount", media._mount(work, "/work", read_only=False), "-i",
            self.download_image, "--work", "/work", "--languages", ",".join(self.languages),
        ]
        if self.vpn:
            command.extend(["--bind-address", identity[1]])
        deadline = time.monotonic() + JOB_TIMEOUT
        payload = json.dumps({"magnet": job["magnet"]}).encode()
        # Never pass search links, URLs, or tracker values through a shell or the process arguments.
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            while proc.poll() is None:
                if self.stop.is_set():
                    raise WorkerStopping
                if self.vpn and self.vpn_identity() != identity:
                    raise WaitingForVPN
                if time.monotonic() > deadline:
                    raise TimeoutError("Download timed out")
                time.sleep(2)
            if proc.returncode:
                if self.vpn and self.vpn_identity() != identity:
                    raise WaitingForVPN
                raise RuntimeError(f"Download container exited with code {proc.returncode}")
        finally:
            # Stop the Docker CLI first so it cannot create a container after cleanup.
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdin.close()
            media._remove(name)
        inspect_download(work, job_id, self.languages)
        self.queue.transition(job_id, "downloaded")

    def transcode(self, job):
        job_id, title = job["id"], movie_title(job["title"])
        work = self.jobs / job_id
        video, subtitles = inspect_download(work / "download", job_id, self.languages)
        output = work / "encoded"
        if output.exists():
            shutil.rmtree(output)
        private_dir(output)
        if os.geteuid() == 0:
            os.chown(output, self.uid, self.gid)
        result, timing = media.encode(video, output, self.media_image, self.uid, self.gid)
        media.verify(result, self.media_image, self.uid, self.gid, source=timing)
        stage = self.staging / job_id
        if stage.exists():
            shutil.rmtree(stage)
        private_dir(stage)
        movie = stage / f"{title}.mp4"
        shutil.copyfile(result, movie)
        for language, text in subtitles.items():
            (stage / f"{title}.{language}.srt").write_bytes(text)
        expected = {movie.name, *(f"{title}.{language}.srt" for language in subtitles)}
        if job.get("poster_url"):
            from .artwork import make_poster

            if make_poster(job["poster_url"], stage, self.media_image, self.uid, self.gid):
                file_info(stage / "poster.jpg", 8 * 1024**2)
                expected.add("poster.jpg")
        if {path.name for path in stage.iterdir()} != expected:
            raise ValueError("Unexpected file in publication staging")
        files = {}
        for path in stage.iterdir():
            path.chmod(0o644)
            with path.open("rb") as file:
                os.fsync(file.fileno())
            files[path.name] = digest(path)
        # The staging parent remains private. The final library directory is readable.
        stage.chmod(0o755)
        sync_directory(stage)
        sync_directory(self.staging)
        info = stage.stat()
        receipt = {"device": info.st_dev, "inode": info.st_ino, "files": files}
        self.queue.transition(job_id, "publishing", receipt=receipt)

    def publish(self, job):
        stage = self.staging / job["id"]
        dest = self.library / movie_title(job["title"])
        receipt = json.loads(job["receipt"])
        if stage.exists():
            rename_new(stage, dest)
        # On restart, identify our exact renamed directory before trusting an existing title.
        info = dest.lstat()
        if (not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) !=
                (receipt["device"], receipt["inode"])):
            raise FileExistsError(errno.EEXIST, "Library destination belongs to another job")
        for name, value in receipt["files"].items():
            file_info(dest / name, media.MAX_OUTPUT)
            if digest(dest / name) != value:
                raise ValueError("Published file does not match the verified copy")
        sync_directory(self.library)
        sync_directory(self.staging)
        self.queue.transition(job["id"], "published")
        self.clean_published(job["id"])

    def clean_published(self, job_id):
        if not HASH.fullmatch(job_id):
            raise ValueError("Invalid scratch key")
        scratch = self.jobs / job_id
        if scratch.exists():
            try:
                shutil.rmtree(scratch)
            except OSError:
                LOG.warning("Published job %s still has private scratch", job_id)

    def process(self, job, task):
        try:
            task(job)
        except WaitingForVPN:
            self.queue.transition(job["id"], "waiting_vpn", detail="Waiting for the configured VPN")
        except WorkerStopping:
            self.queue.transition(job["id"], "queued")
        except Exception as exc:
            LOG.exception("Job %s failed during %s", job["id"], task.__name__)
            if task == self.publish and isinstance(exc, OSError) and exc.errno not in (
                    errno.EEXIST, errno.ENOTEMPTY, errno.ENOENT):
                # The rename may have committed; retry the receipt before reporting a terminal state.
                self.stop.wait(15)
                return
            reason = "The library already contains this title" if isinstance(exc, FileExistsError) else (
                f"{task.__name__.capitalize()} failed ({type(exc).__name__}). Check the operator log.")
            code = None
            if task == self.transcode and isinstance(exc, media.MediaError) and exc.error_code == "source_media":
                code = "source_media"
            self.queue.transition(job["id"], "failed", detail=reason, error_code=code)

    def run(self):
        with (self.queue.root / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            media.LABEL = self.media_label
            self.reclaim_containers()
            self.queue.recover()
            for row in self.queue.published_jobs():
                self.clean_published(row["id"])
            with ThreadPoolExecutor(max_workers=MAX_DOWNLOADS) as downloads, ThreadPoolExecutor(max_workers=1) as processing:
                active = set()
                conversion = None
                while not self.stop.is_set():
                    for future in tuple(active):
                        if future.done():
                            future.result()
                            active.remove(future)
                    vpn_ready = not self.vpn or bool(self.vpn_identity())
                    self.queue.network_available(vpn_ready)
                    while vpn_ready and len(active) < MAX_DOWNLOADS:
                        job = self.queue.claim("queued", "downloading")
                        if not job:
                            break
                        active.add(downloads.submit(self.process, job, self.download))
                    if conversion is None or conversion.done():
                        if conversion:
                            conversion.result()
                        job = self.queue.claim("publishing", "publishing")
                        if job:
                            conversion = processing.submit(self.process, job, self.publish)
                        else:
                            job = self.queue.claim("downloaded", "transcoding")
                            if job:
                                conversion = processing.submit(self.process, job, self.transcode)
                    self.stop.wait(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=("run", "status", "retry"), default="run")
    parser.add_argument("job_id", nargs="?")
    args = parser.parse_args()
    state = os.getenv("QUENTIN_STATE")
    if not state:
        parser.error("Set QUENTIN_STATE to a dedicated private directory")
    queue = Queue(state)
    if args.command in {"status", "retry"}:
        if not args.job_id:
            parser.error(f"{args.command} requires a job ID")
        result = queue.status(args.job_id) if args.command == "status" else queue.retry_failed(args.job_id)
        print(json.dumps(result))
        return
    if args.job_id or not os.getenv("MOVIE_LIBRARY"):
        parser.error("run requires MOVIE_LIBRARY and no job ID")
    languages = tuple(lang.strip().lower() for lang in os.getenv("SUBTITLE_LANGUAGES", "en").split(","))
    worker = Worker(queue, os.environ["MOVIE_LIBRARY"], os.getenv("DOWNLOAD_NETWORK"),
                    os.getenv("DOWNLOAD_VPN_CONTAINER"), languages)
    logging.basicConfig(level=logging.INFO)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.stop.set())
    worker.run()


if __name__ == "__main__":
    main()
