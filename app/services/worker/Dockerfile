# The analytics consumer. Long-polls the usage SQS queue and writes batches
# into the S3 lake; runs as its own ECS service beside the gateway (see
# cdk/stack.py, AnalyticsWorker).
#
# redis was dropped on 2026-12-13: the transport moved from a Redis Stream to
# SNS -> SQS, and the worker no longer speaks to Redis at all.
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "boto3>=1.34"
COPY services/worker/main.py /app/main.py
CMD ["python", "main.py"]
