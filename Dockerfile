FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 ROBO_DB=/data/robo.db
WORKDIR /app

COPY pyproject.toml /src/
COPY robo_binance /src/robo_binance
RUN pip install "/src[painel]"

RUN useradd --create-home --uid 10001 app && mkdir /data && chown app /data
USER app

CMD ["robo-binance", "run"]
