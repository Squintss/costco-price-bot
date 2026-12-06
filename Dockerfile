# Slim, scale-to-zero Cloud Run Job container
# Security guardrail: Playwright and local browser profiles are NEVER installed here.
FROM python:3.12-slim

ARG INSTALL_GMAIL=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Create non-root user for least-privilege execution
RUN useradd --create-home --shell /usr/sbin/nologin botuser

# Copy package metadata and source only (secrets excluded via .dockerignore)
COPY pyproject.toml ./
COPY config.example.yaml ./
COPY src ./src

RUN if [ "$INSTALL_GMAIL" = "true" ]; then \
        pip install --no-cache-dir ".[gcp,gmail]"; \
    else \
        pip install --no-cache-dir ".[gcp]"; \
    fi

USER botuser

ENTRYPOINT ["python", "-m", "costco_bot.job"]
