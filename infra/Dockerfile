FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS deps
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# The embedding model (ADR 0004), downloaded at the revision pinned in
# integrations/embeddings/models.py. Only that package is copied, so this layer is rebuilt when
# the model or its loader changes, not on every code change.
FROM deps AS models
COPY integrations/__init__.py ./integrations/__init__.py
COPY integrations/embeddings ./integrations/embeddings
RUN /opt/venv/bin/python -m integrations.embeddings.fetch download /opt/af/models

FROM deps AS build
COPY README.md LICENSE ./
COPY core ./core
COPY apps ./apps
COPY db ./db
COPY integrations ./integrations
COPY agents ./agents
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin af \
    # Where a worker writes the owner's reports. A volume mounted here starts out as
    # this folder is: the run-time user's.
    && mkdir /reports && chown 10001 /reports
COPY --from=build /opt/venv /opt/venv
COPY --from=models /opt/af/models /opt/af/models
# HF_HUB_OFFLINE: the model is in the image and nothing may be downloaded at run time.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AF_EMBEDDING_MODELS_DIR=/opt/af/models \
    HF_HUB_OFFLINE=1
USER 10001
# Fails the build unless the run-time user can load the model without the network.
RUN python -m integrations.embeddings.fetch check /opt/af/models
