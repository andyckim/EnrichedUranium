# Single-stage build. Python 3.12-slim is the smallest official Python image
# that still has glibc (needed for the cryptography wheel PyJWT[crypto] pulls).
FROM python:3.12-slim

# Build deps for the cryptography wheel + PyJWT, dropped after pip install
# completes. gcc/libffi-dev are kept lean; we don't need full build-essential.
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc libffi-dev && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Layer caching: deps first, then code. Changes to quopilot/* won't bust the
# dependency layer.
COPY pyproject.toml requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt && \
    pip install --no-cache-dir gunicorn

COPY quopilot/ ./quopilot/

# Non-root user — Fly (and most container hosts) prefer this. Owns /app so the
# wsgi.py private-key materialization can write to the working dir.
RUN useradd --create-home --shell /bin/bash --uid 10001 app && \
    chown -R app:app /app
USER app

# Fly injects PORT (defaults to 8080 per fly.toml internal_port). The shell
# form lets ${PORT} expand at runtime. --workers/--threads sized for shared-
# cpu-1x; bump --workers when you scale up the VM size.
ENV PORT=8080
EXPOSE 8080

CMD ["sh", "-c", "exec gunicorn quopilot.wsgi:app \
  --bind 0.0.0.0:${PORT} \
  --workers 2 --threads 4 --timeout 60 \
  --access-logfile - --error-logfile -"]
