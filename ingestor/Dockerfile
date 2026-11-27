FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid appuser --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY pyproject.toml ./
COPY src/ ./src/

RUN pip install --no-cache-dir . \
    && mkdir -p /data/articles /data/state \
    && chown -R appuser:appuser /app /data

USER appuser

ENTRYPOINT ["python", "-m", "ingestor.main"]
