FROM python:3.12-slim-bookworm AS ffmpeg_downloader

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl xz-utils \
  && rm -rf /var/lib/apt/lists/*

WORKDIR /tmp

RUN curl -L -o ffmpeg.tar.xz https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz \
  && tar -xJf ffmpeg.tar.xz \
  && mv ffmpeg-*-amd64-static/ffmpeg /usr/local/bin/ffmpeg \
  && mv ffmpeg-*-amd64-static/ffprobe /usr/local/bin/ffprobe \
  && chmod +x /usr/local/bin/ffmpeg /usr/local/bin/ffprobe

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# libopus: 디스코드 음성 인코딩에 필수 (없으면 소리가 안 나감)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libopus0 \
  && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=ffmpeg_downloader /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg_downloader /usr/local/bin/ffprobe /usr/local/bin/ffprobe

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "app.py"]