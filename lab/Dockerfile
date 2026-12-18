FROM python:3.11-slim

ARG APP_VERSION=v1
ENV APP_VERSION=${APP_VERSION} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir fastapi==0.115.6 uvicorn==0.34.0 httpx==0.28.1 \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin aegis

COPY app.py /app/app.py
RUN chmod 0644 /app/app.py

USER 10001:10001
EXPOSE 8000

CMD ["python", "/app/app.py"]
