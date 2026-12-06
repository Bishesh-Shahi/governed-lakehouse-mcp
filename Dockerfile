# syntax=docker/dockerfile:1
# Pinned image tags; bump deliberately, never float.
FROM ghcr.io/astral-sh/uv:0.12.23 AS uv

FROM python:3.13.18-slim-trixie AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first, for layer caching; --frozen fails if uv.lock is stale.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.13.18-slim-trixie AS runtime
RUN useradd --create-home --uid 10001 govlake  && mkdir /data && chown govlake:govlake /data
WORKDIR /app
COPY --from=build --chown=govlake:govlake /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 GOVLAKE_HOME=/data
USER govlake
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 8000), 2)"]
VOLUME ["/data"]
# Seed synthetic data on first start only, then serve.
CMD ["sh", "-c", "govlake seed --if-missing && exec govlake serve --transport http --host 0.0.0.0 --port 8000"]
