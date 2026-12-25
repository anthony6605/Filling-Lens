# Image for the API, the dashboard and the one-shot `init` job.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1

WORKDIR /srv/filinglens
# Dependencies first (cached layer), then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra ui --no-install-project
COPY src ./src
COPY config ./config
COPY app ./app
RUN uv sync --frozen --no-dev --extra ui

# Bake the embedding model into the image (read-only at run time, no download on startup).
ENV HF_HOME=/opt/hf-cache HF_HUB_OFFLINE=0
RUN python -c "from sentence_transformers import SentenceTransformer as S; S('BAAI/bge-small-en-v1.5')" \
    && chmod -R a+rX /opt/hf-cache
ENV HF_HUB_OFFLINE=1

RUN useradd --uid 10001 --create-home app
USER app
ENV CONFIG_DIR=/srv/filinglens/config
EXPOSE 8020 8502
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8020"]
