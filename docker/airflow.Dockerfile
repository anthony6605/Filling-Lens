# Airflow 3 with FilingLens installed in its own virtualenv (/opt/filinglens/venv).
# DAG tasks run FilingLens code through @task.external_python with that interpreter, so our
# dependency pins never conflict with Airflow's constraints. See docs/DECISIONS.md, D-003.
FROM apache/airflow:slim-3.4.1-python3.12

USER root
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/filinglens/venv \
    UV_PYTHON=/usr/python/bin/python3.12 UV_PYTHON_DOWNLOADS=never

WORKDIR /opt/filinglens/project
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY config ./config
COPY transform ./transform
COPY evals ./evals
RUN uv sync --frozen --no-dev --no-editable \
    && chown -R airflow:0 /opt/filinglens
# Bake the embedding model into the image (read-only at run time, no download on startup).
ENV HF_HOME=/opt/hf-cache
RUN /opt/filinglens/venv/bin/python -c \
      "from sentence_transformers import SentenceTransformer as S; S('BAAI/bge-small-en-v1.5')" \
    && chmod -R a+rX /opt/hf-cache
ENV HF_HUB_OFFLINE=1

USER airflow
# The slim image ships without a Postgres driver or the OpenLineage provider; install both
# extras under Airflow's official constraints (openlineage provider 2.21.2) so nothing else
# in Airflow's environment moves.
RUN pip install --no-cache-dir "apache-airflow[postgres,openlineage]==3.4.1" \
    --constraint https://raw.githubusercontent.com/apache/airflow/constraints-3.4.1/constraints-3.12.txt
WORKDIR /opt/airflow
ENV FILINGLENS_PYTHON=/opt/filinglens/venv/bin/python CONFIG_DIR=/opt/filinglens/project/config \
    TRANSFORM_DIR=/opt/filinglens/project/transform
