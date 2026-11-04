# Base Image
FROM python:3.12-slim-trixie

COPY --from=ghcr.io/astral-sh/uv:0.11.8 /uv /uvx /usr/local/bin/

# Set Environment Variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    # matplotlib 字体缓存目录（避免容器内写 home 失败）
    MPLCONFIGDIR=/tmp/matplotlib \
    UV_LINK_MODE=copy

# System deps: CJK fonts (Regular+Bold) for weather charts.
# The official Python image already includes tzdata.
# fonts-noto-cjk ≈ 90MB，提供 NotoSansCJK-Regular/Bold.ttc（图表字重探测依赖）
# fontconfig 用于 fc-cache，确保 matplotlib 能扫到字体
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-noto-cjk=1:20240730+repack1-1 \
        fontconfig=2.15.0-2.3 \
    && fc-cache -f \
    && test -f /usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc \
    && test -f /usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc \
    && rm -rf /var/lib/apt/lists/*

# Work Directory
WORKDIR /app

# Install Python Dependencies
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev && \
    mkdir -p /tmp/matplotlib && \
    uv run --frozen --no-dev python -c "import matplotlib.font_manager as fm; fm._load_fontmanager(try_read_cache=False)"

# Copy Application Code
COPY . .

# 项目自带圆体中文（思源柔黑，放在 resources/fonts/）装进系统字体目录并刷新缓存。
# 目录为空（尚未提交字体文件）时静默跳过，镜像回退到 Noto CJK，不影响构建。
RUN mkdir -p /usr/share/fonts/opentype/bundled && \
    for font in resources/fonts/*.otf resources/fonts/*.ttf resources/fonts/*.ttc; do \
        if [ -f "$font" ]; then cp "$font" /usr/share/fonts/opentype/bundled/; fi; \
    done && \
    fc-cache -f && \
    uv run --frozen --no-dev python -c "import matplotlib.font_manager as fm; fm._load_fontmanager(try_read_cache=False)"

# Run the Bot
CMD ["uv", "run", "--frozen", "--no-dev", "python", "main.py"]
