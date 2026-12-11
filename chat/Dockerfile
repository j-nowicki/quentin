ARG AGENT_IMAGE=quentin-agent:local
FROM ${AGENT_IMAGE}
USER root
RUN /usr/local/bin/python -m venv /opt/quentin-chat-venv \
    && /opt/quentin-chat-venv/bin/pip install --no-cache-dir 'slack-sdk==3.38.0' \
    && install -d -o 65532 -g 65532 -m 0700 /var/lib/quentin-chat
COPY chat/gateway.py chat/transports.py chat/store.py chat/recovery.py /opt/quentin/chat/
USER 65532:65532
ENTRYPOINT ["/opt/quentin-chat-venv/bin/python", "/opt/quentin/chat/gateway.py"]
