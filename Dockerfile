# DemoBorsa risk platformu — Python 3.12 arka uç imajı (api, ledger-writer, risk-engine,
# limit-engine, agent-runner, simulator ve bootstrap aynı imajı farklı komutla çalıştırır).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Paket meta verisi + kaynak dizinler (dashboard/ bilerek imaja girmez).
# `scripts/` (ör. scripts/run_demo.py) api/ ile yan yana bulunur.
COPY pyproject.toml seed.yaml ./
COPY ledger ./ledger
COPY events ./events
COPY ingest ./ingest
COPY valuation ./valuation
COPY simulator ./simulator
COPY risk ./risk
COPY limits ./limits
COPY api ./api
COPY agent ./agent
COPY backtest ./backtest
COPY config ./config
COPY migrations ./migrations
COPY scripts ./scripts

RUN pip install --no-cache-dir .

EXPOSE 8000

CMD ["python", "-m", "api", "--host", "0.0.0.0", "--port", "8000"]
