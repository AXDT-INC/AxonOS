FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gnupg \
    e2fsprogs \
    util-linux \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian bookworm stable" > /etc/apt/sources.list.d/docker.list \
    && apt-get update && apt-get install -y --no-install-recommends docker-ce-cli \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir Flask>=2.3.0 psycopg2-binary

COPY axonos_gate/session_launcher_service.py /app/session_launcher_service.py
COPY axonos_gate/intelligence_volume.py axonos_gate/intelligence_store.py /app/
COPY axonos_gate/docker_gpu_cli.py axonos_gate/wallet_policy.py axonos_gate/storage_cleanup.py /app/

EXPOSE 8090

CMD ["python3", "/app/session_launcher_service.py"]
