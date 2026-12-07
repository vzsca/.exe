FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATABASE_PATH=/data/exe.sqlite3

WORKDIR /app

RUN groupadd --system --gid 10001 noscape \
    && useradd --system --uid 10001 --gid noscape --home-dir /nonexistent --shell /usr/sbin/nologin noscape \
    && mkdir -p /data \
    && chown -R noscape:noscape /data

COPY pyproject.toml ./
COPY src ./src
RUN python -m pip install --no-cache-dir --disable-pip-version-check .

USER 10001:10001
VOLUME ["/data"]
CMD ["python", "-m", "exe_bot"]
