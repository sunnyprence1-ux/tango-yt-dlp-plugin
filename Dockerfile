FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV PYTHONUNBUFFERED=1
CMD ["sh", "-c", "python web/recorder.py --host 0.0.0.0 --port ${PORT:-8787} --directory ${TANGO_DATA_DIR:-/data} --recordings-directory ${TANGO_RECORDINGS_DIR:-/app/recordings}"]
