"""Run an opt-in Docker smoke test with owned fixtures and an internal-only network.

From the repository root, run:
python3 -B tests/offline_worker_smoke.py --context CONTEXT --scratch DOCKER_SHARED_DIRECTORY

Build the download and media images first. The test retains its unique output directory.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from protection_container.queue import Queue


def bencode(value):
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    if isinstance(value, list):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b"e"


def make_fixture(root, queue):
    source = root / "clip.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=1920x1080:rate=10", "-f", "lavfi", "-i",
                    "anullsrc=r=44100:cl=mono", "-t", "2", "-c:v", "mpeg4", "-c:a", "pcm_s16le",
                    "-metadata", "title=Private fixture tag", str(source)], check=True, timeout=30)
    subtitle = b"1\n00:00:00,000 --> 00:00:01,000\n<i>Fixture subtitle</i>\n"
    files = [(b"clip.mkv", source.read_bytes()), (b"clip.en.srt", subtitle)]
    concatenated = b"".join(data for _, data in files)
    piece = 16 * 1024
    info = bencode({
        b"name": b"Fixture",
        b"piece length": piece,
        b"pieces": b"".join(hashlib.sha1(concatenated[i:i+piece]).digest()
                            for i in range(0, len(concatenated), piece)),
        b"files": [{b"path": [name], b"length": len(data)} for name, data in files],
    })
    key = hashlib.sha1(info).hexdigest()
    work = queue.root / "work" / key / "download"
    scratch = work / (".swarm-" + key) / "Fixture"
    scratch.mkdir(mode=0o700, parents=True)
    (work / f".metadata-{key}.info").write_bytes(info)
    for name, data in files:
        (scratch / name.decode()).write_bytes(data)
    queue.submit("Offline Fixture (2026)", "magnet:?xt=urn:btih:" + key, requester="fixture")
    return key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="dedicated Docker test context")
    parser.add_argument("--scratch", type=Path, required=True, help="existing host path shared with Docker")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="offline-", dir=args.scratch.resolve(strict=True)))
    queue = Queue(root / "state")
    library = root / "library"
    library.mkdir()
    job_id = make_fixture(root, queue)
    network = "quentin-offline-" + uuid.uuid4().hex[:12]
    docker = [os.getenv("DOCKER_BIN", "docker"), "--context", args.context]
    ident = subprocess.check_output(docker + ["network", "create", "--internal", network], text=True).strip()
    print(f"Fixture: {root}", flush=True)
    try:
        internal = subprocess.check_output(docker + ["network", "inspect", "-f", "{{.Internal}}", ident], text=True)
        if internal.strip() != "true":
            raise RuntimeError("The test requires an internal-only network")
        env = os.environ.copy()
        env.pop("DOWNLOAD_VPN_CONTAINER", None)
        env.update(DOCKER_CONTEXT=args.context, QUENTIN_STATE=str(queue.root), MOVIE_LIBRARY=str(library),
                   DOWNLOAD_NETWORK=network, SUBTITLE_LANGUAGES="en", PYTHONDONTWRITEBYTECODE="1")
        with (root / "worker.log").open("w") as log:
            proc = subprocess.Popen([sys.executable, "-B", "-m", "protection_container.worker"],
                                    cwd=Path(__file__).resolve().parents[1], env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 180
                previous = None
                while time.monotonic() < deadline:
                    status = queue.for_requester("fixture", job_id)
                    if status["state"] != previous:
                        print(json.dumps(status), flush=True)
                        previous = status["state"]
                    if previous == "published":
                        break
                    if previous == "failed" or proc.poll() is not None:
                        raise RuntimeError(f"Worker failed; see {root / 'worker.log'}")
                    time.sleep(0.5)
                else:
                    raise RuntimeError("Timed out waiting for fixture publication")
            finally:
                proc.terminate()
                proc.wait(timeout=45)
        folder = library / status["title"]
        result = folder / (status["title"] + ".mp4")
        sidecar = folder / (status["title"] + ".en.srt")
        if status["subtitles"] != ["en"] or sidecar.read_text().splitlines()[-1] != "Fixture subtitle":
            raise RuntimeError("Published subtitle did not match the expected sanitized SRT")
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-of", "json", "-show_entries",
                                         "stream=codec_name,width,height,channels:format_tags=title", str(result)])
        streams = json.loads(probe)["streams"]
        if ([entry["codec_name"] for entry in streams] != ["h264", "aac"]
                or (streams[0]["width"], streams[0]["height"], streams[1]["channels"]) != (1920, 1080, 2)
                or b"Private fixture tag" in probe or (queue.root / "work" / job_id).exists()):
            raise RuntimeError("Output profile, metadata or scratch cleanup check failed")
        print(json.dumps({"streams": streams, "size": result.stat().st_size, "subtitle": sidecar.name,
                          "private_scratch_removed": True, "outbound_network": False}), flush=True)
    finally:
        subprocess.run(docker + ["network", "rm", ident], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
