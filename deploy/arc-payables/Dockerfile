FROM docker.io/library/python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

COPY --from=ghcr.io/astral-sh/uv:0.12.17@sha256:10787c682e4184e4f290de1171fd4703dc63de99221f10fe1c99002ce7fa9acc /uv /uvx /bin/

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/
COPY migrations/ ./migrations/
COPY deploy/arc-payables/worker_healthcheck.py ./deploy/arc-payables/worker_healthcheck.py

RUN uv sync --frozen --no-dev \
    && install -d -m 0700 -o 10001 -g 10001 /app/data /app/backups

USER 10001:10001
EXPOSE 8000

CMD ["uvicorn", "arc_payables.api:app", "--host", "0.0.0.0", "--port", "8000"]
