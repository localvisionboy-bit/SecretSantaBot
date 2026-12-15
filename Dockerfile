FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/data/santa.db

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY santa_bot.py .

# каталог под базу создаём заранее: без него sqlite не откроет /data/santa.db
# (VOLUME в Dockerfile нельзя — Railway требует свои Volumes из панели)
RUN mkdir -p /data

CMD ["python", "santa_bot.py"]
