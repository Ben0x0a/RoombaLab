# Image of RoombaLab. Used by: docker-compose.yml. Uses: pyproject.toml, uv.lock, vendor/, src/, public/.
FROM python:3.12-slim-bookworm
COPY --from=astral/uv:0.12.13 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
# Dependencies first (cached layer), resolved exactly from uv.lock.
COPY pyproject.toml uv.lock .python-version ./
COPY vendor ./vendor
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY public ./public
RUN uv sync --frozen --no-dev && mkdir -p /data /db
EXPOSE 8080
# Unhealthy when the lab is not recording (GET /api/health answers 503), not only when the page is down.
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
  CMD ["/app/.venv/bin/python", "-c", "import os, urllib.request as u; u.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '8080')}/api/health\", timeout=8)"]
CMD ["/app/.venv/bin/python", "-m", "roombalab.server"]
