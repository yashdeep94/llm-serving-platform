# The mock engine, for local work only. Never deployed -- the real inference
# tier is vllm/vllm-openai on a GPU instance.
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "fastapi>=0.110" "uvicorn[standard]>=0.29"
COPY mock_vllm.py .
EXPOSE 8080
CMD ["python", "mock_vllm.py"]
