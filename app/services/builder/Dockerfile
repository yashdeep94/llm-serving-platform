# Document building, extracted. Local experiment and the shape the production
# design adopts -- in AWS this is a Lambda, because the work is bursty,
# stateless and scales to zero between file requests.
#
# Context is app/, because this image needs the gateway's own artifacts.py:
# the service is transport in front of the SAME builders, not a second
# implementation of them.
FROM python:3.12-slim
WORKDIR /app

# The GATEWAY'S requirements file, not a hand-written copy of the parts this
# service happens to need. A duplicated dependency list drifts silently -- the
# first draft of this file pinned pypdf>=4.0 and python-pptx>=0.6 against the
# gateway's >=5.0 and >=1.0, which would have had the two services building
# the same document with different libraries. Installing a few unused
# packages is a much smaller price than that.
COPY services/gateway/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/gateway/artifacts.py /app/gateway/artifacts.py
COPY services/gateway/tracing.py  /app/gateway/tracing.py
COPY services/gateway/readers.py /app/gateway/readers.py
# core.py carries everything that decides what comes back, so that this
# service and the Lambda in Dockerfile.lambda return byte-identical responses.
# Omitting it is not a subtle failure: main.py imports it at module scope and
# the container exits on ModuleNotFoundError.
COPY services/builder/core.py     /app/core.py
COPY services/builder/main.py     /app/main.py
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
