FROM docker.io/library/python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

RUN pip install --no-cache-dir uv

# Dependencies first, so code changes do not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .

# Task logs and task state. Created here so the volumes get the right owner.
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /tmp/ofsaa_logs /tmp/ofsaa_task_state \
    && chown app:app /tmp/ofsaa_logs /tmp/ofsaa_task_state
USER app

EXPOSE 8000

# One worker only: running tasks and WebSocket sessions are held in memory.
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
