# The emulated network: Open vSwitch, Mininet, the live network, and the internal
# API that runs the agent's test copies. Each test copy gets its own throwaway Ryu
# controller, hence the second Python environment. Must run privileged.
FROM ubuntu:24.04

RUN apt-get update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
       mininet openvswitch-switch iperf3 iproute2 net-tools iputils-ping \
       curl ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

RUN curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PROJECT_ENVIRONMENT=/venv RYU_VENV=/ryu
ENV PATH=/venv/bin:$PATH PYTHONPATH=/app

COPY controller/requirements.txt controller/build-constraints.txt /tmp/
RUN uv venv /ryu --python 3.9 -q \
    && VIRTUAL_ENV=/ryu uv pip install -q \
       --build-constraints /tmp/build-constraints.txt -r /tmp/requirements.txt

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --python 3.12 -q

COPY controller/ controller/
COPY network/ network/
COPY slicing/ slicing/
COPY eval/ eval/
COPY docker/network-entrypoint.sh /usr/local/bin/network-entrypoint
RUN chmod +x /usr/local/bin/network-entrypoint  # git on Windows may not keep the mode

EXPOSE 8000 8001
ENTRYPOINT ["network-entrypoint"]
CMD ["python", "-m", "slicing.live"]
