FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=UTC
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY anchorline ./anchorline
COPY config ./config
COPY Procfile run.sh ./
RUN chmod +x run.sh && useradd -m app && mkdir -p /data && chown app /data
USER app
ENV DATA_DIR=/data RULES_PATH=/data/rules.yaml ALPACA_BASE_URL=https://paper-api.alpaca.markets
EXPOSE 8000
CMD ["./run.sh"]
