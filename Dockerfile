# BEMO B4 relay image (Azure Container Apps).
# Standard library only: no pip install, small image, fast cold start.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BEMO_CLOUD_MODE=1 \
    BEMO_RELAY_HOST=0.0.0.0 \
    BEMO_RELAY_PORT=8787

WORKDIR /app
COPY relay_server.py /app/relay_server.py
COPY bemo_persona.py /app/bemo_persona.py

RUN useradd --create-home --uid 10001 bemo && chown -R bemo:bemo /app
USER bemo

EXPOSE 8787
CMD ["python", "/app/relay_server.py"]
