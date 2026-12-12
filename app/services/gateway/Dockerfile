# CHANGED from the class stack in two ways, both deliberate.
#
# 1. MULTI-STAGE: the SPA is built here and baked into the image. The gateway
#    serves it (design §9, Option D), so UI and API ship as ONE artifact that
#    cannot drift -- there is no deploy where the API moved and the UI did not.
#
# 2. BUILD CONTEXT IS `app/`, NOT `services/gateway/`. It has to be: the UI
#    lives outside the service directory and Docker cannot copy from above its
#    context. CDK therefore builds this with
#        ContainerImage.fromAsset(app_dir, file="services/gateway/Dockerfile")
#    and `docker build` by hand needs `-f services/gateway/Dockerfile .` from
#    the app/ directory.

# $BUILDPLATFORM, not linux/amd64: this stage emits static files, which have
# no architecture. Pinning it to amd64 would run npm and Vite under emulation
# on an Apple Silicon machine for no benefit at all. Only the runtime stage
# below has to be amd64, because that is what Fargate runs.
FROM --platform=$BUILDPLATFORM node:22-alpine AS ui
WORKDIR /ui
# package files first, so a source-only change does not reinstall node_modules
COPY ui/package.json ui/package-lock.json ./
RUN npm ci
COPY ui/ ./
RUN npm run build

FROM --platform=linux/amd64 python:3.12-slim
WORKDIR /app
COPY services/gateway/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# The WHOLE service directory, not a list of modules.
#
# It used to name main.py and limits.py explicitly. Every module added after
# that -- pipeline, tools, auth, artifacts -- was silently left out of
# the image, so the container died on import while the tests, which run from
# the source tree, stayed green. A list of files that has to be edited by hand
# whenever a file is added is a list that will be wrong.
COPY services/gateway/ ./
COPY --from=ui /ui/dist /app/ui
ENV UI_DIR=/app/ui
EXPOSE 8000
# ONE uvicorn worker on purpose. The gateway is async and I/O bound, and any
# per-process state you add would be duplicated per worker (the Week 3
# per-worker cache problem again). Scale with more tasks.
#
# This is also why the token bucket and admission counters live in Valkey: at
# more than one task, in-process counters enforce N times the intended limit.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-keep-alive", "75"]
