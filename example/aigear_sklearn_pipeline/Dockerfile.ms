FROM python:3.12.16-slim-bookworm@sha256:62ed8e07e544e8555c5d93748d5275015136b7f5c52b5e8679b4de339c3779d3
COPY --from=ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0 /uv /bin/uv

# Fixed by aigear/common/constant.py (VENV_BASE_DIR). Do NOT change.
ENV VENV_BASE=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_LINK_MODE=copy

# venv name must match venv_ms in env.json.
ENV VENV_MS=${VENV_BASE}/ms

WORKDIR /ms

COPY uv_env/ /uv_env/

RUN --mount=type=cache,target=/root/.cache/uv \
    UV_PROJECT_ENVIRONMENT=${VENV_MS} \
    uv sync --project /uv_env --package aigear-ms --locked --no-dev \
 && test -x ${VENV_MS}/bin/aigear-task

COPY . .

ENV PORT=50051 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
