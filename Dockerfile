FROM python:3.12-alpine

RUN apk add --no-cache ca-certificates ffmpeg nodejs \
    && wget -q --tries=3 -O /usr/local/bin/yt-dlp \
       https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp \
    && chmod 0755 /usr/local/bin/yt-dlp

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
