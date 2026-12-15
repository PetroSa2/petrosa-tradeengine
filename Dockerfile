# syntax=docker/dockerfile:1.4
# Enable BuildKit for advanced caching features
# Multi-stage Dockerfile for Petrosa Trading Engine
FROM public.ecr.aws/docker/library/python:3.11-alpine AS builder

# Build tools stay in this stage only: a locked package without a musllinux
# wheel (nats-py is a source distribution) can still build here.
RUN apk add --no-cache \
    gcc \
    g++ \
    musl-dev \
    libffi-dev \
    linux-headers

# uv installs exactly what uv.lock pins (petrosa_k8s#1646). The lock equals the
# package set of the image that ran before this change, including the
# OpenTelemetry instrumentations that opentelemetry-bootstrap used to add.
COPY --from=ghcr.io/astral-sh/uv:0.11.24 /uv /bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /opt/venv && \
    uv sync --locked --no-dev --no-install-project

# Shipped stage: runtime libraries, the locked venv and the runtime code only
FROM public.ecr.aws/docker/library/python:3.11-alpine AS production

# Build arguments
ARG VERSION=dev
ARG COMMIT_SHA=unknown
ARG BUILD_DATE=unknown

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/opt/venv/bin:$PATH" \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    APP_VERSION="${VERSION}" \
    SERVICE_VERSION="${VERSION}" \
    COMMIT_SHA="${COMMIT_SHA}" \
    BUILD_DATE="${BUILD_DATE}" \
    MONGODB_URI="mongodb://localhost:27017/test" \
    MONGODB_DATABASE="test"

# Metadata labels
LABEL org.opencontainers.image.title="Petrosa Trading Engine" \
      org.opencontainers.image.description="Signal-driven trading execution engine" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${COMMIT_SHA}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.source="https://github.com/petrosa/petrosa-tradeengine" \
      org.opencontainers.image.vendor="Petrosa" \
      org.opencontainers.image.licenses="MIT"

# Runtime libraries only (libstdc++ for numpy); no compilers in the shipped image
RUN apk add --no-cache \
    curl \
    ca-certificates \
    libstdc++

# Create app user
RUN addgroup -S appuser && adduser -S -G appuser appuser

# Locked virtual environment from the builder stage
COPY --from=builder /opt/venv /opt/venv

# Set work directory
WORKDIR /app
RUN chown appuser:appuser /app

# Copy only the runtime code: tests/, requirements-dev.txt, docs/ and scripts/
# stay out of the shipped image
COPY --chown=appuser:appuser profiler_init.py ./
COPY --chown=appuser:appuser contracts/ contracts/
COPY --chown=appuser:appuser shared/ shared/
COPY --chown=appuser:appuser tradeengine/ tradeengine/
COPY --chown=appuser:appuser tradeengine_probe/ tradeengine_probe/

# Switch to app user
USER appuser

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run the application
CMD ["uvicorn", "tradeengine.api:app", "--host", "0.0.0.0", "--port", "8000"]
