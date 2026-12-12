FROM python:3.11-slim-bookworm

# Stockfish из репозитория Debian: обычная сборка x86-64, работает на любом процессоре Render
RUN apt-get update \
 && apt-get install -y --no-install-recommends stockfish \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    STOCKFISH_PATH=/usr/games/stockfish

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY run.py .

# Render передаёт порт в переменной PORT
CMD ["python", "run.py"]
