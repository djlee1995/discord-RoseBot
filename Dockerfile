FROM python:3.14-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# ffmpeg: 데비안 공식 패키지 사용
#   (정적 빌드는 컨테이너에서 https 스트리밍 시 DNS 조회 세그폴트(-11) 발생)
# libopus0: 디스코드 음성 인코딩에 필수
# curl/unzip: 아래 Deno 설치용
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
    curl \
    unzip \
    ca-certificates \
  && rm -rf /var/lib/apt/lists/*

# Deno: 유튜브가 내는 자바스크립트 챌린지(서명/n-sig)를 yt-dlp가 풀 때 필요.
#   없으면 "Signature solving failed" 로 음원 주소를 못 받아온다.
#   (윈도우 exe는 yt-dlp.exe에 포함돼 있어 별도 설치가 필요 없음)
RUN curl -fsSL -o /tmp/deno.zip \
      https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip \
 && unzip -q /tmp/deno.zip -d /usr/local/bin \
 && chmod +x /usr/local/bin/deno \
 && rm /tmp/deno.zip \
 && deno --version

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "app.py"]