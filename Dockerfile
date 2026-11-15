# One image, three entrypoints. The API, the research agent and the UI share
# the same dependency set, and building once keeps them on identical versions -
# which matters here because the A2A protocol version and the Pydantic schemas
# have to agree across the two agent processes.
#
# The MCP servers are not separate images on purpose: MCP's stdio transport
# means the broker spawns them as child processes of whichever agent uses them.
# See docs/architecture.md.

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# curl is used by the compose healthchecks; build-essential is needed by a few
# of the spaCy/Presidio wheels on slim.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl build-essential \
    && rm -rf /var/lib/apt/lists/*

# Dependencies first so a source change does not re-resolve the environment.
COPY pyproject.toml README.md ./
COPY src/agentmesh/__init__.py src/agentmesh/__init__.py
RUN pip install --upgrade pip setuptools wheel \
    && pip install ".[ui]"

# Presidio downloads a spaCy model on first use if one is missing, which would
# mean a 400 MB pull at runtime inside a container. Install the small model at
# build time instead; AGENTMESH_PII_SPACY_MODEL can point at a larger one.
RUN python -m spacy download en_core_web_sm

COPY src/ src/
COPY ui/ ui/
COPY data/ data/
RUN pip install --no-deps -e .

# Run unprivileged. /app/var holds the SQLite databases and must be writable.
RUN useradd --create-home --uid 10001 agentmesh \
    && mkdir -p /app/var \
    && chown -R agentmesh:agentmesh /app
USER agentmesh

ENV PYTHONPATH=/app/src \
    AGENTMESH_DATA_DIR=/app/data \
    AGENTMESH_STATE_DIR=/app/var

EXPOSE 8000 8100 8501

# Overridden per service in docker-compose.yml.
CMD ["python", "-m", "agentmesh.api.main"]
