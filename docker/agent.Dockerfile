# The agent and its public API. Talks to the LLM and asks the network container to
# run measurements. No Open vSwitch, no privileges: compose drops every capability.
FROM python:3.12-slim

RUN apt-get update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --quiet uv

ENV UV_PROJECT_ENVIRONMENT=/venv PATH=/venv/bin:$PATH PYTHONPATH=/app
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --python 3.12 -q

COPY network/ network/
COPY slicing/ slicing/

USER 1000:1000
EXPOSE 8090
CMD ["uvicorn", "slicing.api:app", "--host", "0.0.0.0", "--port", "8090"]
