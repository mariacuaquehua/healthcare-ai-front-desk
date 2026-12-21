# Cloud Run (Docker container - Python 3.12), per blueprint Layer 1.
FROM python:3.12-slim

WORKDIR /app

# Minimal system dependencies (extend if google-cloud-dlp or other libraries
# ever need more).
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
# Approved demo content, for `docker run` on anyone's machine (README, "Try
# it on your machine"). On GCP the app never reads it: the ingest job reads
# the bucket's approved/ (ADR-035).
COPY content/ ./content/

# Cloud Run injects $PORT; it defaults to 8080 so local runs match prod.
ENV PORT=8080
# Local demo: load content/ into the in-memory Practice Brain at startup.
# Ignored on GCP (src/app/main.py checks is_configured_for_gcp).
ENV SEED_DEMO_CONTENT=true
EXPOSE 8080

# Unprivileged user (good practice, in line with the design's "least
# privilege", even though this is at the OS level rather than IAM).
RUN useradd --create-home appuser
USER appuser

CMD ["sh", "-c", "uvicorn src.app.main:app --host 0.0.0.0 --port ${PORT}"]
