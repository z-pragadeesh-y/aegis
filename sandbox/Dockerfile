FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN pip install --no-cache-dir filelock \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin aegis
COPY execute_action.py /app/execute_action.py
RUN chmod 0644 /app/execute_action.py
USER 10001:10001
CMD ["python", "execute_action.py"]
