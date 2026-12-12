# The extracted limiter. Local experiment only -- never deployed.
#
# Context is app/, because this image needs services/gateway/limits.py: the
# service is a transport in front of the SAME module the monolith runs, not a
# second implementation of it. See services/limiter/main.py for why that is
# the only arrangement that makes the comparison mean anything.
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir \
    "fastapi>=0.110" "uvicorn[standard]>=0.29" "redis>=5.0" "pydantic>=2.6"

# The gateway's modules, read-only as far as this service is concerned. Copied
# to their own directory so an import here can never shadow one there.
COPY services/gateway/limits.py /app/gateway/limits.py
COPY services/limiter/main.py /app/main.py

EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
