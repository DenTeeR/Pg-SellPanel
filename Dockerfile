FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra redis

COPY alembic.ini ./
COPY migrations ./migrations
COPY bot ./bot

ENV PATH="/app/.venv/bin:$PATH"
RUN useradd --create-home --uid 10001 bot
USER bot

# Apply pending migrations, then start polling.
CMD ["sh", "-c", "alembic upgrade head && exec python -m bot"]
