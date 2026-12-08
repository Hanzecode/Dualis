# wing-a/docker/python.Dockerfile — Wing A's Python process (main.py).
#
# This single process covers order sizing, both Python-side risk checks,
# TWAP slicing, the Alpaca quote feed, AND the FastAPI dashboard API —
# main.py starts uvicorn on a background thread itself, so there's nothing
# extra to run for the dashboard backend.
#
# Build from the wing-a/ directory as context:
#   docker build -f docker/python.Dockerfile -t dualis-wing-a .

FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# main.py's logging setup assumes logs/ already exists, and the mandatory
# SQLite trade-history DB defaults to data/wing_a_trades.db.
RUN mkdir -p logs data

# 8000 = the FastAPI dashboard API main.py starts internally.
EXPOSE 8000

CMD ["python", "main.py"]
