FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PROJECTS_ROOT=/workspace/projects \
    PORT=5000 \
    MCP_PORT=8001

WORKDIR /app

COPY requirements.txt .
# git: used by the planned Jenkins/branch flow and by "Clone from Git URL".
# Auth for the Orchestrate agent is NOT baked in: pass ORCHESTRATE_* at runtime (--env-file .env).
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

# Run as a non-root user. /data holds runs, cases, the project registry and the knowledge base.
# /workspace/projects is where the repositories under analysis are mounted (read-only is enough).
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data /workspace/projects \
    && chown -R appuser:appuser /data /app /home/appuser
USER appuser

VOLUME ["/data"]
EXPOSE 5000 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','5000')+'/healthz',timeout=3)"

# Web UI on :5000 and MCP server (streamable-http) on :8001/mcp
CMD ["python", "run.py"]
