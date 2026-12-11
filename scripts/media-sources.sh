#!/bin/sh
# Usage: media-sources.sh OUTPUT.tar.gz [MEDIA_IMAGE [DOWNLOAD_IMAGE]]
set -eu
exec python3 - "$@" <<'PY'
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import quote

if not 2 <= len(sys.argv) <= 4:
    sys.exit("Usage: media-sources.sh OUTPUT.tar.gz [MEDIA_IMAGE [DOWNLOAD_IMAGE]]")
target = Path(sys.argv[1]).absolute()
if target.exists():
    sys.exit("Output already exists; choose a fresh archive path")
media = sys.argv[2] if len(sys.argv) >= 3 else "quentin-media:local"
downloader = sys.argv[3] if len(sys.argv) == 4 else "quentin-download:local"
docker = os.getenv("DOCKER_BIN", "docker")
snapshot = "https://snapshot.debian.org"
curl = ["curl", "-fsSL", "--proto", "=https", "--retry", "3", "--connect-timeout", "10", "--max-time", "180"]


def run(image, program, *args):
    return subprocess.check_output([docker, "run", "--rm", "--pull=never", "--network=none",
        "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", "65532:65532",
        "--memory=128m", "--pids-limit=32", "--entrypoint", program, image, *args])


def collect_sources(root, package, version):
    output = root / "sources" / package
    output.mkdir(parents=True)
    metadata = json.loads(subprocess.check_output(curl + [
        f"{snapshot}/mr/package/{quote(package, safe='')}/{quote(version, safe='')}/srcfiles?fileinfo=1"]))
    if metadata.get("package") != package or metadata.get("version") != version:
        raise ValueError(f"Debian Snapshot returned a different package for {package} {version}")
    for entry in metadata["result"]:
        sha1 = entry["hash"]
        if not re.fullmatch(r"[a-f0-9]{40}", sha1):
            raise ValueError("Invalid snapshot file hash")
        filename = metadata["fileinfo"][sha1][0]["name"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+~:-]*", filename):
            raise ValueError("Unexpected source archive filename")
        path = output / filename
        if path.exists():
            raise ValueError("Duplicate source archive filename")
        subprocess.run(curl + ["-o", str(path), f"{snapshot}/file/{sha1}"], check=True)
        if hashlib.sha1(path.read_bytes()).hexdigest() != sha1:
            raise ValueError(f"Snapshot file checksum mismatch: {filename}")
    descriptors = list(output.glob("*.dsc"))
    if len(descriptors) != 1:
        raise ValueError(f"Expected one Debian source descriptor for {package}")
    dsc = descriptors[0].read_text()
    if f"\nSource: {package}\n" not in dsc or f"\nVersion: {version}\n" not in dsc:
        raise ValueError("Debian source descriptor identity mismatch")
    checksums = re.search(r"^Checksums-Sha256:\n((?: [^\n]+\n)+)", dsc, re.MULTILINE)
    if not checksums:
        raise ValueError("Missing Debian SHA-256 checksums")
    expected = {}
    for line in checksums[1].splitlines():
        checksum, size, name = line.split()
        expected[name] = (checksum, int(size))
    found = {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size)
             for p in output.iterdir() if p != descriptors[0]}
    if expected != found:
        raise ValueError(f"Source files differ from signed descriptor contents for {package}")
    print(f"Verified Debian source files for {package} {version}", flush=True)


target.parent.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(dir=target.parent) as temp:
    root = Path(temp) / "quentin-media-sources"
    inventory = root / "inventory"
    inventory.mkdir(parents=True)
    packages = set()
    for role, image, wanted in (("media", media, ("ffmpeg", "libx264-")),
                                ("download", downloader, ("python3-libtorrent",))):
        identity = subprocess.check_output([docker, "image", "inspect", "-f",
            "{{.Id}} {{.Os}}/{{.Architecture}}", image], text=True).strip()
        (inventory / f"{role}-image.txt").write_text(f"{image}\n{identity}\n")
        fmt = r'${db:Status-Abbrev}\t${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n'
        rows = [line.split("\t")[1:] for line in run(image, "dpkg-query", "-W", "-f=" + fmt).decode().splitlines()
                if line.startswith("ii \t")]
        (inventory / f"{role}-packages.tsv").write_text("binary\tversion\tsource\tsource_version\n" +
            "".join("\t".join(row) + "\n" for row in rows))
        for pattern in wanted:
            matches = [row for row in rows if (row[0].split(":")[0].startswith(pattern) if pattern.endswith("-")
                                                else row[0].split(":")[0] == pattern)]
            if len(matches) != 1:
                raise ValueError(f"Expected exactly one installed {pattern} package in {role} image")
            binary, _, source, version = matches[0]
            packages.add((source, version))
            name = binary.split(":")[0]
            (inventory / f"{name}-copyright").write_bytes(run(image, "cat", f"/usr/share/doc/{name}/copyright"))
    (inventory / "ffmpeg-buildconf.txt").write_bytes(run(media, "ffmpeg", "-hide_banner", "-buildconf"))
    for package, version in sorted(packages):
        collect_sources(root, package, version)
    (root / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(root)}\n"
        for p in sorted(root.rglob("*")) if p.is_file()))
    packed = Path(temp)/"bundle.tar.gz"
    with packed.open("wb") as file, gzip.GzipFile(fileobj=file, filename="", mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    info = tarfile.TarInfo(str(path.relative_to(root.parent)))
                    info.size, info.mode = path.stat().st_size, 0o644
                    with path.open("rb") as source:
                        archive.addfile(info, source)
    os.link(packed, target)
print(f"{hashlib.sha256(target.read_bytes()).hexdigest()}  {target.name}")
PY
