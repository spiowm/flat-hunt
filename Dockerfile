FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

# Every pass runs in new threads, and by default they spread over many memory arenas
# that are rarely given back. Two arenas take a tenth less after sixteen passes
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    TZ=Europe/Kyiv \
    MALLOC_ARENA_MAX=2 \
    FLAT_HUNT_DB=/data/flathunt.db \
    FLAT_HUNT_CONFIG=/app/config.yaml

WORKDIR /app

# Manifests first, so the dependency layer is cached between builds
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-dev

COPY flathunt/ ./flathunt/
COPY config.yaml ./
RUN uv sync --locked --no-dev

# The web server sends these to every browser that can unpack them
RUN gzip -9 --keep flathunt/webapp/*

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8080

# Answers 503 when the collector has not finished anything for too long
HEALTHCHECK --interval=5m --timeout=20s --start-period=5m \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/health', timeout=15)"

CMD ["flat-hunt", "run"]
