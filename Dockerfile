FROM python:3.11-slim

RUN useradd -m -u 1000 user

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860

COPY pyproject.toml ./
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir .

COPY --chown=user:user migrations ./migrations
COPY --chown=user:user prompts ./prompts
COPY --chown=user:user mcp_servers ./mcp_servers
COPY --chown=user:user app ./app
COPY --chown=user:user scripts ./scripts

USER user

EXPOSE 7860

# Single worker is required for in-process SSE EventHub, SingleFlight, and stdio MCP subprocess.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860} --workers 1"]
