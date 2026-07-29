FROM python:3.14-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# ffmpeg: 데비안 공식 패키지 사용
#   (정적 빌드는 컨테이너에서 https 스트리밍 시 DNS 조회 세그폴트(-11) 발생)
# libopus0: 디스코드 음성 인코딩에 필수
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
  && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "app.py"]