FROM python:3.12.16-slim-trixie AS server
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements/server.txt /requirements/server.txt
RUN pip install --no-cache-dir -r /requirements/server.txt

FROM server AS orchestrator
COPY . /app

FROM server AS video-deps
COPY requirements/video.txt /requirements/video.txt
RUN pip install --no-cache-dir -r /requirements/video.txt

FROM video-deps AS video
COPY . /app

FROM server AS audio-deps
COPY requirements/audio.txt /requirements/audio.txt
RUN pip install --no-cache-dir -r /requirements/audio.txt

FROM audio-deps AS audio
COPY . /app

FROM server AS test-system
ENV PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium-headless-shell
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium-headless-shell=156.0.8078.149-1~deb13u1 espeak-ng=1.52.0+dfsg-5 \
    && rm -rf /var/lib/apt/lists/*

FROM test-system AS test
COPY --from=audio-deps /usr/local/lib/python3.12/site-packages/ /usr/local/lib/python3.12/site-packages/
COPY --from=video-deps /usr/local/lib/python3.12/site-packages/ /usr/local/lib/python3.12/site-packages/
COPY requirements/test.txt /requirements/test.txt
RUN pip install --no-cache-dir -r /requirements/test.txt
COPY . /app
CMD ["pytest", "-q"]

FROM nginx:1.30.8-alpine-slim AS gateway
COPY gateway/default.conf.template /etc/nginx/templates/default.conf.template
COPY gateway/proxy.conf /etc/nginx/telemed/proxy.conf
COPY frontend/ /usr/share/nginx/html/
