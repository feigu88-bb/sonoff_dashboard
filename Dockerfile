# SONOFF MINI-1GSP dashboard
# Works on x86-64 and on ARM (Raspberry Pi 3/4/5, most NAS boxes).
FROM python:3.12-slim

# Time-zone data, so daily energy totals split at your local midnight (set TZ at run time)
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

# Run as an unprivileged user; settings and history live in /data
RUN useradd --system --uid 1000 --home-dir /app sonoff \
 && mkdir -p /data && chown sonoff /data

WORKDIR /app
COPY server.py index.html ./

ENV SONOFF_DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    TZ=Etc/UTC

USER sonoff
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status == 200 else 1)"

CMD ["python3", "server.py"]
