# orgrecon image. Build from the repo root:
#   docker build -f docker/Dockerfile -t orgrecon .
# docker/run.sh builds it for you on first use.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ORGRECON_PORT=8765

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY orgrecon.py ./
COPY recon/ recon/
COPY docker/entrypoint.sh docker/serve.py docker/

# Runs as a non-root user. run.sh overrides the UID/GID with yours so
# reports written to the mounted folder are owned by you.
RUN chmod 755 docker/entrypoint.sh \
    && useradd --create-home --uid 10001 orgrecon \
    && mkdir /data && chown orgrecon /data
USER orgrecon

VOLUME /data
EXPOSE 8765
ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["serve"]
