FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Stamped by the GitHub build so the dashboard can show when this image was built.
ARG BUILD_TIME=""
ENV BUILD_TIME=$BUILD_TIME \
    DATA_DIR=/app/data \
    TZ=Pacific/Auckland \
    PYTHONUNBUFFERED=1

EXPOSE 8300

# ONE worker only: the scheduler runs inside the app and must exist once.
CMD ["gunicorn", "-b", "0.0.0.0:8300", "-w", "1", "--threads", "4", "--timeout", "120", "app:app"]
