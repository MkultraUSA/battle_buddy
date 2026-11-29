# Multi-stage build for Battle Buddy
# Build: docker build -t ghcr.io/mkultrausa/battle_buddy:main-$(git rev-parse --short HEAD) .
# Run: docker run -p 9001:9001 --env-file config.env ghcr.io/mkultrausa/battle_buddy:main-<sha>

# Stage 1: Builder — install dependencies
FROM python:3.12-slim AS builder

WORKDIR /app

# Install system dependencies for faster-whisper/ctranslate2
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Copy dependency files first for layer caching
COPY pyproject.toml requirements.txt requirements-dev.txt ./

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt -r requirements-dev.txt

# Stage 2: Runtime — minimal image
FROM python:3.12-slim

WORKDIR /app

# Install runtime system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy application code
COPY . .

# Create non-root user
RUN useradd -m -u 1000 app && chown -R app:app /app
USER app

# Expose port
EXPOSE 9001

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:9001/public || exit 1

# Default command — same entrypoint as production (audio_receiver serves the
# Flask app with threaded=True on :9001; there is no modules.web module).
CMD ["python", "audio_receiver.py", "--port", "9001"]