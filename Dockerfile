FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -U yt-dlp

WORKDIR /app
COPY bot.py /app/bot.py
ENV PYTHONUNBUFFERED=1 \
    WORK_DIR=/tmp/dlwork

CMD ["python", "-u", "/app/bot.py"]
