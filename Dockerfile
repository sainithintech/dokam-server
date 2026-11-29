FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir fastapi uvicorn requests
COPY main.py store.py ./
COPY static ./static
# Codes, price and payments live here: mount a persistent disk at /data.
ENV DATA_DIR=/data
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips=*"]
