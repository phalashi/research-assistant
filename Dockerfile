FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY pyproject.toml ./
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir .

COPY migrations ./migrations
COPY prompts ./prompts
COPY mcp_servers ./mcp_servers
COPY app ./app
COPY scripts ./scripts

EXPOSE 8000

# Single worker is required for in-process SSE EventHub, SingleFlight, and stdio MCP subprocess.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
