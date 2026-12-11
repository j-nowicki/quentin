"""Run all untrusted media parsing in disposable Docker containers."""

import hashlib
import json
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path
import selectors
import stat
import subprocess
import time


DOCKER = os.environ.get("DOCKER_BIN", "docker")
LABEL = "org.quentin.protection-container.role=media"
OUTPUT_NAME = "movie.mp4"
MAX_OUTPUT = 8 * 1024**3
MAX_LOG = 64 * 1024
PROBE_TIMEOUT = 90
ENCODE_TIMEOUT = 12 * 60 * 60
DECODE_CHECK_TIMEOUT = 6 * 60 * 60
DURATION_TOLERANCE = 2.0
MAX_SOURCE_TAIL = 5.0
INHERITED_TAIL_TOLERANCE = 0.5
INPUT_FORMATS = "mov,matroska,webm,avi,mpegts,mpeg"
PROBE_FIELDS = (
    "format=format_name,duration:"
    "stream=index,codec_type,codec_name,width,height,pix_fmt,color_transfer,channels,duration,start_time:"
    "stream_disposition=attached_pic:"
    "chapter=id"
)
LOG = logging.getLogger(__name__)


class MediaError(RuntimeError):
    """A media stage failed and must not publish its output."""

    def __init__(self, message, error_code="processing"):
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class SourceTiming:
    path: Path
    duration: float
    indexes: tuple
    starts: tuple
    demuxer: str


def run_bounded(argv, timeout, output_limit=MAX_LOG, *, split_stderr=False):
    """Collect bounded output and enforce a wall-clock limit."""
    output = bytearray()
    diagnostics = bytearray()
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if split_stderr else subprocess.STDOUT,
    ) as process, selectors.DefaultSelector() as readable:
        readable.register(process.stdout, selectors.EVENT_READ, output)
        if split_stderr:
            readable.register(process.stderr, selectors.EVENT_READ, diagnostics)
        try:
            while readable.get_map():
                remaining = deadline - time.monotonic()
                events = readable.select(remaining) if remaining > 0 else ()
                if not events:
                    raise MediaError("command timed out")
                for key, _ in events:
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        readable.unregister(key.fileobj)
                        continue
                    if len(output) + len(diagnostics) + len(chunk) > output_limit:
                        raise MediaError("command exceeded its output limit")
                    key.data.extend(chunk)
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            process.kill()
            process.wait()
            raise
    if split_stderr:
        return process.returncode, bytes(output), bytes(diagnostics)
    return process.returncode, bytes(output)


def _diagnostic(output):
    message = output.decode("utf-8", errors="replace")
    return " ".join(message.split())[-500:] or "no diagnostic output"


def _remove(name):
    result, output = run_bounded([DOCKER, "rm", "--force", name], 20)
    if result and b"No such container:" not in output:
        raise MediaError(f"could not clean up media container: {_diagnostic(output)}")


def cleanup_orphans():
    """Call under the single-worker lock before resuming queued jobs."""
    result, output = run_bounded(
        [DOCKER, "ps", "--all", "--quiet", "--filter", f"label={LABEL}"], 20
    )
    if result:
        raise MediaError(f"could not check for leftover media containers: {_diagnostic(output)}")
    for container_id in output.decode("ascii").splitlines():
        _remove(container_id)


def _mount(path, target, *, read_only):
    # Docker --mount uses CSV syntax. Do not allow untrusted filename text
    # to introduce extra fields or mount options.
    path = str(path.absolute())
    if any(character in path for character in ',\n\r"'):
        raise MediaError("unsupported character in mount path")
    return f"type=bind,source={path},target={target}" + (",readonly" if read_only else "")


def _file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size <= 0:
        raise MediaError("expected a single-link, nonempty regular media file")
    return info


def _container(input_file, image, uid, gid, phase, program, args, timeout, output_dir=None,
               *, source_errors=False, output_limit=MAX_LOG):
    _file(input_file)
    if uid <= 0 or gid <= 0:
        raise MediaError("media container requires an unprivileged UID and GID")
    identity = hashlib.sha256(os.fsencode(input_file.absolute())).hexdigest()[:24]
    name = f"protection-container-media-{identity}-{phase}"
    argv = [
        DOCKER, "run", "--name", name, "--label", LABEL, "--rm", "--pull=never",
        "--network=none", "--read-only", "--user", f"{uid}:{gid}",
        "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=64", "--cpus=1.5", "--memory=1536m", "--memory-swap=1536m",
        "--ulimit", "core=0:0", "--ulimit", f"fsize={MAX_OUTPUT}:{MAX_OUTPUT}",
        "--log-driver=none", "--no-healthcheck", "--shm-size=8m",
        "--mount", _mount(input_file, "/input", read_only=True),
    ]
    if output_dir is not None:
        argv += ["--mount", _mount(output_dir, "/output", read_only=False)]
    argv += ["--entrypoint", program, image, *args]
    try:
        result, output, diagnostics = run_bounded(argv, timeout, output_limit, split_stderr=True)
        if result:
            message = _diagnostic(diagnostics or output)
            # Docker/runtime failures and encoder limits are service errors.
            invalid_data = ("Invalid data found", "corrupt decoded frame", "Error processing packet")
            code = "source_media" if source_errors and result == 1 and any(x in message for x in invalid_data) else "processing"
            raise MediaError(f"{phase} exited {result}: {message}", code)
        if diagnostics:
            LOG.warning("%s: %s", phase, _diagnostic(diagnostics))
        return output
    finally:
        _remove(name)


def _probe(path, image, uid, gid, phase, allowed_formats):
    output = _container(
        path, image, uid, gid, phase, "/usr/bin/ffprobe",
        [
            "-v", "error", "-protocol_whitelist", "file",
            "-format_whitelist", allowed_formats,
            "-show_entries", PROBE_FIELDS, "-of", "json", "/input",
        ],
        PROBE_TIMEOUT,
        source_errors=phase == "input-probe",
    )
    try:
        data = json.loads(output)
        duration = float(data["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("nonpositive or nonfinite duration")
        if not isinstance(data.get("streams"), list):
            raise ValueError("missing streams")
        return data, duration
    except (ValueError, TypeError, KeyError) as error:
        code = "source_media" if phase == "input-probe" else "processing"
        raise MediaError("media probe did not return valid stream and duration metadata", code) from error


def _number(value):
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _packets(path, index, image, uid, gid, interval, demuxer):
    raw = _container(
        path, image, uid, gid, "input-timing", "/usr/bin/ffprobe",
        ["-v", "error", "-protocol_whitelist", "file", "-format_whitelist", demuxer,
         "-select_streams", str(index), "-read_intervals", interval,
         "-show_entries", "packet=pts_time,duration_time", "-of", "compact=p=0", "/input"],
        PROBE_TIMEOUT, source_errors=True, output_limit=512 * 1024,
    )
    for line in raw.decode("ascii", "replace").splitlines():
        fields = dict(field.split("=", 1) for field in line.split("|") if "=" in field)
        stamp = _number(fields.get("pts_time"))
        if stamp is not None:
            yield stamp, _number(fields.get("duration_time"))


def _source_timing(path, image, uid, gid, duration, streams, format_name):
    indexes = tuple(stream.get("index") for stream in streams)
    if not all(type(index) is int and index >= 0 for index in indexes):
        raise MediaError("source stream indexes are missing", "source_media")
    demuxer = str(format_name).split(",", 1)[0]
    if demuxer not in INPUT_FORMATS.split(","):
        raise MediaError("source container is outside the supported profile", "source_media")
    # Pin later seeks to the demuxer identified by the initial input probe.
    starts = tuple(min((stamp for stamp, _ in _packets(path, index, image, uid, gid, "%+#16", demuxer)), default=None)
                   for index in indexes)
    if None not in starts and abs(starts[0] - starts[1]) > DURATION_TOLERANCE:
        raise MediaError(
            f"source video/audio start times differ by {abs(starts[0] - starts[1]):.3f}s",
            "source_media",
        )
    return SourceTiming(path, duration, indexes, starts, demuxer)


def _source_ends(source, image, uid, gid):
    if None in source.starts:
        return None
    origin = min(source.starts)
    interval = f"{max(origin, origin + source.duration - 10):.3f}%"
    ends = tuple(max((stamp + length - origin
                      for stamp, length in _packets(source.path, index, image, uid, gid, interval, source.demuxer)
                      if length is not None and length > 0), default=None)
                 for index in source.indexes)
    return ends if None not in ends else None


def _video_dimensions(video):
    width = video.get("width", 0)
    height = video.get("height", 0)
    return (
        isinstance(width, int) and isinstance(height, int)
        and 2 <= min(width, height) <= 1080 and max(width, height) <= 1920
    )


def encode(input_file: Path, output_dir: Path, image: str, uid: int, gid: int) -> tuple[Path, SourceTiming]:
    """Write one new MP4 and return the input timing for independent verification."""
    if output_dir.is_symlink() or not output_dir.is_dir() or any(output_dir.iterdir()):
        raise MediaError("the encoder requires a private, empty output directory")
    source, duration = _probe(input_file, image, uid, gid, "input-probe", INPUT_FORMATS)
    streams = source["streams"]
    video = next(
        (
            item for item in streams
            if item.get("codec_type") == "video"
            and item.get("disposition", {}).get("attached_pic", 0) == 0
        ),
        None,
    )
    audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
    if video is None or audio is None or not _video_dimensions(video):
        raise MediaError("source must have a video stream up to 1080p and an audio stream", "source_media")
    if video.get("color_transfer") in {"smpte2084", "arib-std-b67"}:
        raise MediaError("HDR input is outside the supported profile", "source_media")
    timing = _source_timing(input_file, image, uid, gid, duration, (video, audio), source["format"].get("format_name"))
    _container(
        input_file, image, uid, gid, "encode", "/usr/bin/ffmpeg",
        [
            "-nostdin", "-xerror", "-v", "error", "-n",
            "-protocol_whitelist", "file", "-format_whitelist", INPUT_FORMATS,
            "-threads", "2", "-i", "/input",
            "-map", "0:V:0", "-map", "0:a:0",
            "-map_metadata", "-1", "-map_metadata:s", "-1", "-map_chapters", "-1",
            "-filter_threads", "1", "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-c:v", "libx264", "-threads:v", "2", "-preset", "veryfast",
            "-crf", "22", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "2", "-b:a", "160k",
            "-movflags", "+faststart", "-f", "mp4", f"/output/{OUTPUT_NAME}",
        ],
        ENCODE_TIMEOUT, output_dir, source_errors=True,
    )
    return output_dir / OUTPUT_NAME, timing


def _check_output(output_file, image, uid, gid, source=None):
    if output_file.name != OUTPUT_NAME or list(output_file.parent.iterdir()) != [output_file]:
        raise MediaError("encoder produced unexpected output entries")
    if _file(output_file).st_size > MAX_OUTPUT:
        raise MediaError("encoded file exceeds its output limit")
    result, duration = _probe(output_file, image, uid, gid, "output-probe", "mov")
    streams = result["streams"]
    if (
        len(streams) != 2
        or [(item.get("codec_type"), item.get("codec_name")) for item in streams]
        != [("video", "h264"), ("audio", "aac")]
        or not _video_dimensions(streams[0])
        or streams[0].get("pix_fmt") != "yuv420p"
        or streams[1].get("channels") != 2
        or result.get("chapters")
    ):
        raise MediaError("output is not the expected H.264/AAC stereo MP4")
    starts = tuple(_number(stream.get("start_time")) for stream in streams)
    lengths = tuple(_number(stream.get("duration")) for stream in streams)
    if None in starts or not all(length is not None and length > 0 for length in lengths):
        raise MediaError("output track timing is missing")
    ends = tuple(start + length for start, length in zip(starts, lengths))
    if abs(starts[0] - starts[1]) > DURATION_TOLERANCE:
        raise MediaError("output video/audio start times differ by more than two seconds")
    if source and abs(duration - source.duration) > DURATION_TOLERANCE:
        raise MediaError("encoded duration differs from source by more than two seconds")
    if source and None not in source.starts:
        lead_shift = (starts[0] - starts[1]) - (source.starts[0] - source.starts[1])
        if abs(lead_shift) > DURATION_TOLERANCE:
            raise MediaError("encoding changed the relative start of video and audio")
    if any(abs(end - duration) > DURATION_TOLERANCE for end in ends):
        # A small tail can be inherent to the source. Require actual input
        # packet endpoints and preserve both tracks' coverage to accept it.
        source_ends = _source_ends(source, image, uid, gid) if source else None
        if not source_ends:
            raise MediaError("output tracks do not cover the full movie")
        if max(abs(end - source.duration) for end in source_ends) > MAX_SOURCE_TAIL:
            raise MediaError("a source track ends more than five seconds early", "source_media")
        if max(abs(end - expected) for end, expected in zip(ends, source_ends)) > INHERITED_TAIL_TOLERANCE:
            raise MediaError("output shortened or extended a track relative to the source")
    return duration


def verify(output_file: Path, image: str, uid: int, gid: int, *, source=None) -> None:
    """Verify the artifact in fresh read-only containers and decode it fully."""
    _check_output(output_file, image, uid, gid, source)
    _container(
        output_file, image, uid, gid, "decode-check", "/usr/bin/ffmpeg",
        [
            "-nostdin", "-xerror", "-v", "error",
            "-protocol_whitelist", "file", "-format_whitelist", "mov",
            "-threads", "2", "-i", "/input", "-map", "0:v:0", "-map", "0:a:0",
            "-f", "null", "-",
        ],
        DECODE_CHECK_TIMEOUT,
    )
