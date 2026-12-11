#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
docker build -f protection_container/download/Dockerfile -t quentin-download:local protection_container/download
docker build -f protection_container/Dockerfile.media -t quentin-media:local .
docker build -f protection_container/Dockerfile.service -t quentin-service:local .
docker build -f agent/Dockerfile -t quentin-agent:local .
docker build -f chat/Dockerfile --build-arg AGENT_IMAGE=quentin-agent:local -t quentin-chat:local .
