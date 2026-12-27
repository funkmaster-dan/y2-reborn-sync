FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app.py ./
COPY static ./static

EXPOSE 8080
VOLUME ["/data", "/music", "/transcoded"]

CMD ["python3", "/app/app.py"]
