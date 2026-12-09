FROM python:3.12-slim@sha256:d764629ce0ddd8c71fd371e9901efb324a95789d2315a47db7e4d27e78f1b0e9
WORKDIR /app
COPY requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt && mkdir /data && chown 10001:10001 /data
COPY server.py .
COPY templates/ templates/
USER 10001:10001
CMD ["python", "server.py"]
