# OpsPilot API (and the one-shot seed job in docker-compose.yml).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# DejaVu: the messy-PDF generator embeds a Unicode TTF for its homoglyph and multilingual fixtures.
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, so source edits do not invalidate the dependency layer.
COPY pyproject.toml README.md ./
COPY src ./src
# Editable install: settings resolve configs/ and data/ relative to the source tree (/app).
# `neural` adds fastembed + ONNX Runtime (CPU, no PyTorch); model weights download on first use, not at build.
RUN pip install -e ".[anthropic,openai,gemini,neural]"

COPY configs ./configs
COPY scripts ./scripts
COPY evals ./evals

RUN useradd --create-home --uid 10001 opspilot \
    && mkdir -p /app/data \
    && chown -R opspilot:opspilot /app
USER opspilot

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz', timeout=2)"
CMD ["uvicorn", "opspilot.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "10"]
