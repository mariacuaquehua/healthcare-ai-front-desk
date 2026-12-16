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

# Cloud Run injects $PORT; it defaults to 8080 so local runs match prod.
ENV PORT=8080
EXPOSE 8080

# Unprivileged user (good practice, in line with the design's "least
# privilege", even though this is at the OS level rather than IAM).
RUN useradd --create-home appuser
USER appuser

CMD ["sh", "-c", "uvicorn src.app.main:app --host 0.0.0.0 --port ${PORT}"]
