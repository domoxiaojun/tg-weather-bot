# Multi-stage build: resolve Python dependencies with uv, ship a minimal runtime.
# Runs as root by default (paired with cap_drop: ALL in compose) and supports
# arbitrary custom UID:GID via `docker run --user` or `CONTAINER_USER` in compose.
FROM python:3.12-slim-trixie AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11.8 /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project


FROM python:3.12-slim-trixie AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    XDG_CONFIG_HOME=/tmp/.config \
    PATH="/app/.venv/bin:$PATH"

# System fallback CJK fonts for rare glyphs beyond the bundled GB2312 rounded font.
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-noto-cjk=1:20240730+repack1-1 \
    && test -f /usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc \
    && test -f /usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY . .

# Allow any custom runtime UID:GID (--user / K8s runAsUser / CONTAINER_USER) to
# read app code, venv, and fonts, and write /app/data & /app/logs when unmounted.
RUN chmod -R a+rX /app \
    && mkdir -p /app/data /app/logs \
    && chmod 1777 /app/data /app/logs

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["/app/.venv/bin/python", "scripts/healthcheck.py"]

CMD ["/app/.venv/bin/python", "main.py"]
