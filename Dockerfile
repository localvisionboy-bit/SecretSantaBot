FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/data/santa.db

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY santa_bot.py .

# база лежит в томе, чтобы пережить пересоздание контейнера
VOLUME ["/data"]

CMD ["python", "santa_bot.py"]
