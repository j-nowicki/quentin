FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.17@sha256:03bdc89bb9798628846e60c3a9ad19006c8c3c724ccd2985a33145c039a0577b /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends git build-essential ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/hermes
RUN git init -q && git fetch --depth=1 https://github.com/NousResearch/hermes-agent.git 75cd420b3ba1b83185020c6d4506d7cc53b12e2b && git checkout -q FETCH_HEAD && rm -rf .git
RUN uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python
RUN rm -rf tests docs website ui-tui web plans infographic optional-skills skills datagen-config-examples .github \
    && find . -type f -iname 'soul.md' -delete \
    && test -z "$(find . -iname 'soul.md' -print -quit)"

FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
COPY --from=build /opt/hermes /opt/hermes
WORKDIR /opt/quentin
COPY agent/reader.py agent/film_tools.py agent/run.py ./agent/
COPY skills/jellyfin-movie ./skills/jellyfin-movie
ENV PYTHONPATH=/opt/hermes PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
ENTRYPOINT ["/opt/hermes/.venv/bin/python", "/opt/quentin/agent/run.py"]
