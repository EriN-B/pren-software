# The dog simulator with the real core, browser viewer and sleep-to-zero gateway in one container.
# Build from the repo root:  docker build -f apps/sim-host/sim.Dockerfile -t dog-sim .
# Run:  docker run -p 8000:8000 dog-sim
# Deploying on Coolify: docs/simulator/homelab.md

FROM node:22-alpine AS viewer
WORKDIR /viewer
COPY apps/dog-simulator/package.json apps/dog-simulator/package-lock.json ./
RUN npm ci
COPY apps/dog-simulator ./
RUN npm run build

FROM python:3.12-slim

# osmesa: headless MuJoCo rendering; libgl/glib/sm/xext: OpenCV & MediaPipe; libportaudio2: sounddevice import.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libosmesa6 libgl1 libglib2.0-0 libsm6 libxext6 libportaudio2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

ENV MUJOCO_GL=osmesa \
    PYOPENGL_PLATFORM=osmesa \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    SIM_STATIC_DIR=/app/viewer \
    SIM_IDLE_TIMEOUT=60

WORKDIR /app
COPY packages/dog-protocol packages/dog-protocol
COPY apps/sim-host apps/sim-host
COPY apps/robot apps/robot
COPY --from=viewer /viewer/dist /app/viewer

# Install CPU-only PyTorch first so Ultralytics does not pull gigabytes of CUDA wheels,
# then install the core packages (dog-core, dog-perception, dog-recorder) and the simulator host.
RUN uv venv /app/.venv --python 3.12 \
    && uv pip install --python /app/.venv/bin/python \
        --index-url https://download.pytorch.org/whl/cpu \
        torch torchvision \
    && uv pip install --python /app/.venv/bin/python \
        --extra-index-url https://download.pytorch.org/whl/cpu \
        --index-strategy unsafe-best-match \
        apps/robot/dog-core \
        apps/robot/dog-perception \
        apps/robot/dog-recorder \
        packages/dog-protocol \
        apps/sim-host \
        ncnn

EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s \
    CMD ["/app/.venv/bin/python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://localhost:{os.environ[\"PORT\"]}/healthz')"]
CMD ["/app/.venv/bin/python", "-m", "dog_sim_host.gateway"]
