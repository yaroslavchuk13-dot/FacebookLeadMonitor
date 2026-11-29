# Server image: Python program + Chromium with the extension + remote screen (noVNC).
# Build and run from the project folder: docker compose up -d --build
FROM python:3.14-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99

# chromium      — browser that runs the extension
# xvfb          — virtual screen for the browser (the server has no monitor)
# fluxbox       — tiny window manager (windows and the extension popup behave normally)
# x11vnc+novnc  — look at that screen from your own browser (log in to Facebook, press Start)
# supervisor    — starts everything and restarts what crashed
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      chromium xvfb fluxbox x11vnc novnc websockify supervisor \
      fonts-noto fonts-noto-color-emoji tzdata procps \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY lead_monitor ./lead_monitor
COPY extension ./extension
COPY config ./config
COPY deploy ./deploy

# Folders kept between restarts (docker volumes): database, logs, browser profile.
RUN mkdir -p data logs /home/app/profile \
 && chmod +x deploy/*.sh \
 && chown -R app:app /app /home/app

USER app
EXPOSE 6080
HEALTHCHECK --interval=1m --timeout=10s --start-period=2m --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('EXTENSION_PORT','8765'), timeout=5)"

ENTRYPOINT ["/app/deploy/entrypoint.sh"]
