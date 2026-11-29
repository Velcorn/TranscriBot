FROM python:3.12-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
COPY whisper.py signal_bot.py dienstplan.py ./
RUN mkdir -p /app/data
CMD ["uv", "run", "--no-sync", "signal_bot.py"]
