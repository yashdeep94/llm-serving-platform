# The load generator, as a container on the same network as what it measures.
#
# WHY NOT JUST RUN IT ON THE LAPTOP
# ---------------------------------
# Because on Docker Desktop for macOS, localhost:8000 is not the gateway -- it
# is a userland proxy forwarding into the VM. That proxy intermittently
# refuses bursts of new connections: identical runs came back either clean or
# as 400/400 "ConnectError: All connection attempts failed", with the
# containers untouched (restarts=0, no OOM, curl fine a second later).
#
# A flaky transport is survivable when you are measuring something large. It
# is fatal here, where the whole question is whether one extra hop costs a
# millisecond or ten -- the noise was bigger than the signal.
#
# Inside the network it is container to container: no proxy, no macOS socket
# layer, and a closer model of production anyway, where the ALB reaches the
# task over the VPC rather than through anyone's laptop.
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir "httpx>=0.27"
COPY experiments/bench.py /app/bench.py
COPY experiments/compare.py /app/compare.py
ENTRYPOINT ["python"]
CMD ["compare.py"]
