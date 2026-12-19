# verdict-agent — single container: FastAPI (/api/v1, /docs) + Gradio UI (/) on port 7860.
# Runs as non-root uid 1000 with a writable $HOME; the embedding model is baked in for fast cold starts.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /uvx /bin/

RUN useradd --create-home --uid 1000 user
USER user

ENV HOME=/home/user \
    PATH=/home/user/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_CACHE_DIR=/home/user/.cache/uv \
    FASTEMBED_CACHE_PATH=/home/user/.cache/fastembed \
    HF_HOME=/home/user/.cache/huggingface \
    GRADIO_ANALYTICS_ENABLED=False \
    TRUSTED_PROXY_HOPS=1 \
    DATA_DIR=/home/user/app/data

WORKDIR /home/user/app

# Dependencies first (cached layer), then the project itself.
COPY --chown=user pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY --chown=user . .
RUN uv sync --frozen --no-dev && mkdir -p data "$FASTEMBED_CACHE_PATH"

# Pre-download the default embedding model at build time so cold starts are fast (no network needed at runtime).
# Another EMBEDDING_MODEL set at runtime is downloaded on first start instead.
RUN python -c "from app.rag.embeddings import make_embedder; make_embedder('fastembed').embed_query('warm-up')"

EXPOSE 7860
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]
