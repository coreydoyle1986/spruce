FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SPRUCE_PORT=8490

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY constraints.txt pyproject.toml README.md ./
COPY src ./src
COPY docker/entrypoint.py /entrypoint.py
RUN chmod a+r /entrypoint.py \
    && pip install --no-cache-dir -c constraints.txt . \
    && chmod -R a+rX /app

LABEL org.opencontainers.image.title="spruce" \
      org.opencontainers.image.version="1.0.3" \
      org.opencontainers.image.description="Self-hosted NAS media library cleanup and duplicate manager."

EXPOSE 8490
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8490/health', timeout=4)"
ENTRYPOINT ["python", "/entrypoint.py"]
CMD ["-m", "spruce"]
