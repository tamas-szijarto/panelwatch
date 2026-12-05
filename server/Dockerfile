FROM python:3.12-slim
WORKDIR /srv
COPY server/requirements.txt server/requirements.txt
RUN pip install --no-cache-dir -r server/requirements.txt
COPY server/app server/app
COPY index.html .
COPY assets assets
ENV PW_DATA_DIR=/data PW_WEB_ROOT=/srv
VOLUME /data
EXPOSE 8000
WORKDIR /srv/server
# one worker: SQLite + in-process rate limits; behind a TLS proxy (Fly, Render, Caddy...)
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
