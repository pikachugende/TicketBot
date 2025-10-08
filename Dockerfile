# Syntax: https://docs.docker.com/engine/reference/builder/
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC

# Systemabhängige Abhängigkeiten (für einige Wheels / uvloop)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Non-root User
RUN useradd -m botuser && chown -R botuser:botuser /app
USER botuser

# Kein Port nötig (Discord Bot arbeitet über WebSocket)

# Start
CMD ["python", "main.py"]

