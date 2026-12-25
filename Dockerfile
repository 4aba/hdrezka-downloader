FROM python:3.12-alpine

RUN apk add --no-cache ca-certificates ffmpeg nodejs \
    && pip install --no-cache-dir "yt-dlp[default]"

WORKDIR /app
COPY hdrezka.py ./
COPY webapp ./webapp

ENV HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/data \
    DOWNLOADS_DIR=/downloads

VOLUME ["/data", "/downloads"]
EXPOSE 8080

CMD ["python3", "-m", "webapp.server"]
