# Cloud Run (Docker container - Python 3.12), per blueprint Layer 1.
FROM python:3.12-slim

WORKDIR /app

# Minimal system dependencies (extend if google-cloud-dlp or other libraries
# ever need more).
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# Exact versions, and each file must match its hash (ADR-068). The test
# tools are in that list for CI; the image doesn't need them, nor pip,
# which carries an old copy of setuptools (CVE-2025-47273).
RUN python -m pip install --no-cache-dir pip==26.3.1 \
    && python -m pip install --no-cache-dir --require-hashes -r requirements.txt \
    && python -m pip uninstall -y pytest iniconfig pluggy pip

COPY front_desk_agent/ ./front_desk_agent/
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
