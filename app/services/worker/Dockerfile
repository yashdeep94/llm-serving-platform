# The analytics consumer. Local experiment; in production this is Firehose
# (or a Lambda on the EventBridge bus) and there is no container to own.
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "redis>=5.0"
COPY services/worker/main.py /app/main.py
CMD ["python", "main.py"]
