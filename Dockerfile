# BEMO B4 relay image (Azure Container Apps).
# Needs numpy + ffmpeg only because the cloud reply now runs BEMO's own chip
# voice filter (scripts/voice/bemo_robot.py) so online audio matches offline.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BEMO_CLOUD_MODE=1 \
    BEMO_RELAY_HOST=0.0.0.0 \
    BEMO_RELAY_PORT=8787

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir numpy==2.1.3

WORKDIR /app
COPY relay_server.py /app/relay_server.py
COPY bemo_persona.py /app/bemo_persona.py
COPY bemo_chip.py /app/bemo_chip.py
COPY bemo_voice.py /app/bemo_voice.py
COPY bemo_robot.py /app/bemo_robot.py

RUN useradd --create-home --uid 10001 bemo && chown -R bemo:bemo /app
USER bemo

EXPOSE 8787
CMD ["python", "/app/relay_server.py"]
