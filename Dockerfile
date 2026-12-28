FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    PATH="/app/.venv/bin:${PATH}" \
    PORT=8080

WORKDIR /app

# Candidate deployments pass the exact approved source SHA at build time.  The
# normal service build leaves it empty; the paused V7 readback requires the
# candidate image to prove its source rather than echoing request metadata.
ARG V7_PAPER_SOURCE_COMMIT=""
ENV V7_PAPER_SOURCE_COMMIT=${V7_PAPER_SOURCE_COMMIT}
LABEL org.opencontainers.image.revision=${V7_PAPER_SOURCE_COMMIT}

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY . .
RUN python -m pip install --upgrade pip uv \
    && uv sync --frozen --no-dev \
    && uv run --no-sync python -m scripts.check_ues_revision \
    && uv run --no-sync python -c "from us_equity_snapshot_pipelines.research.intraday_orders import DayJournal"

# Keep the application timeout below Cloud Run/Scheduler's 600-second ceiling so
# Gunicorn can return a controlled failure instead of being killed at the edge.
CMD ["gunicorn", "--bind", ":8080", "--workers", "1", "--threads", "1", "--timeout", "570", "longbridge_platform.main:app"]
