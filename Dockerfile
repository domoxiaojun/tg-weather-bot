# Multi-stage build: resolve Python dependencies with uv, ship a minimal non-root runtime.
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
    PATH="/app/.venv/bin:$PATH"

# System fallback CJK fonts for rare glyphs beyond the bundled GB2312 rounded font.
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-noto-cjk=1:20240730+repack1-1 \
    && test -f /usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc \
    && test -f /usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --chown=appuser:appuser . .

RUN mkdir -p /app/data /app/logs && chown -R appuser:appuser /app/data /app/logs

USER appuser

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["/app/.venv/bin/python", "scripts/healthcheck.py"]

CMD ["/app/.venv/bin/python", "main.py"]
