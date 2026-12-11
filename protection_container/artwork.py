"""Fetch a bounded poster from the film archive and re-encode it offline."""
import http.client
import json
import logging
import os
from pathlib import Path
import ssl
import tempfile
from urllib.parse import urlsplit

from agent.reader import PublicHTTPS, destination
from . import media

MAX_POSTER = 4 * 1024 * 1024
LOG = logging.getLogger(__name__)


def validate_url(url):
    host, _ = destination(url)
    if host not in {"impawards.com", "www.impawards.com"} or not urlsplit(url).path.lower().endswith((".jpg", ".jpeg")):
        raise ValueError("Choose a JPEG from the IMP Awards archive")
    return url


def fetch(url):
    host, target = destination(validate_url(url))
    conn = PublicHTTPS(host, timeout=8, context=ssl.create_default_context())
    try:
        conn.request("GET", target, headers={"Accept": "image/jpeg", "User-Agent": "Quentin/1.0"})
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "image/jpeg":
            raise ValueError("Poster source did not return a JPEG")
        return response.read(MAX_POSTER + 1)
    finally:
        conn.close()


def make_poster(url, stage, image, uid, gid):
    if not url:
        return False
    try:
        picture = canonical_poster(fetch(url), stage, image, uid, gid)
    except (OSError, ValueError, media.MediaError, http.client.HTTPException):
        LOG.warning("Optional artwork could not be verified")
        return False
    with (stage / "poster.jpg").open("xb") as target:
        target.write(picture)
    return True


def jpeg_dimensions(raw):
    """Read bounded JPEG SOF dimensions without invoking an image decoder."""
    if not raw.startswith(b"\xff\xd8"):
        return {}
    offset = 2
    while offset + 4 <= len(raw):
        if raw[offset] != 255:
            return {}
        while offset < len(raw) and raw[offset] == 255:
            offset += 1
        if offset >= len(raw):
            return {}
        marker = raw[offset]
        offset += 1
        if marker in {0xD9, 0xDA}:
            return {}
        if marker in {0x01, *range(0xD0, 0xD8)}:
            continue
        size = int.from_bytes(raw[offset:offset + 2], "big")
        if size < 2 or offset + size > len(raw):
            return {}
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            if size < 8:
                return {}
            return {"height": int.from_bytes(raw[offset + 3:offset + 5], "big"),
                    "width": int.from_bytes(raw[offset + 5:offset + 7], "big")}
        offset += size
    return {}


def canonical_poster(raw, stage, image, uid, gid):
    if not 0 < len(raw) <= MAX_POSTER or not raw.startswith(b"\xff\xd8"):
        raise ValueError("poster must be JPEG up to 4 MiB")
    with tempfile.TemporaryDirectory(prefix="poster-", dir=stage) as tmp:
        work = Path(tmp)
        work.chmod(0o755)
        source = work / "source.jpg"
        source.write_bytes(raw)
        source.chmod(0o644)
        result = media._container(source, image, uid, gid, "poster-probe", "/usr/bin/ffprobe",
            ["-v", "error", "-protocol_whitelist", "file", "-format_whitelist", "jpeg_pipe,image2",
             "-show_entries", "stream=codec_name,width,height", "-of", "json", "/input"], 20)
        streams = json.loads(result).get("streams", [])
        if len(streams) != 1:
            raise ValueError("poster needs exactly one image")
        image_info = streams[0]
        width, height = image_info.get("width", 0), image_info.get("height", 0)
        if (image_info.get("codec_name") != "mjpeg" or type(width) is not int or type(height) is not int
                or not 100 <= width <= 5000 or not width < height <= 6000 or width * height > 12000000):
            raise ValueError("poster must be a bounded portrait JPEG")
        output = work / "output"
        output.mkdir(mode=0o700)
        if os.geteuid() == 0:
            os.chown(output, uid, gid)
        media._container(source, image, uid, gid, "poster-encode", "/usr/bin/ffmpeg",
            ["-nostdin", "-v", "error", "-n", "-protocol_whitelist", "file",
             "-format_whitelist", "jpeg_pipe,image2", "-i", "/input", "-map", "0:v:0",
             "-map_metadata", "-1", "-frames:v", "1", "-threads", "1", "-c:v", "mjpeg",
             "-q:v", "2", "-f", "image2", "/output/poster.jpg"], 30, output_dir=output)
        encoded = output / "poster.jpg"
        media._file(encoded)
        if encoded.stat().st_size > MAX_POSTER:
            raise ValueError("encoded poster too large")
        # A fresh sandbox validates the output independently of the parser that
        # handled the untrusted input. Root never decodes image content itself.
        media._container(encoded, image, uid, gid, "poster-verify", "/usr/bin/ffmpeg",
            ["-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
             "-protocol_whitelist", "file", "-format_whitelist", "jpeg_pipe,image2",
             "-i", "/input", "-map", "0:v:0", "-frames:v", "1", "-threads", "1",
             "-f", "null", "-"], 20)
        raw = encoded.read_bytes()
        if jpeg_dimensions(raw) != {"width": width, "height": height} or not raw.endswith(b"\xff\xd9"):
            raise ValueError("encoded poster dimensions or terminator changed")
        return raw
