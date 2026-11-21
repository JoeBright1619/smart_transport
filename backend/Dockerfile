# syntax=docker/dockerfile:1

# --- Base: shared dependencies and app code ---
FROM python:3.11-slim AS base

# procps provides `pgrep`, used by the gps-worker healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .


# --- Worker: RabbitMQ consumer ---
FROM base AS worker

CMD ["python", "-m", "app.workers.gps_worker"]


# --- Runtime: FastAPI backend (default target — must be last) ---
FROM base AS runtime

EXPOSE 8000

CMD ["uvicorn", "main:app", "--reload", "--host", "0.0.0.0", "--port", "8000"]
