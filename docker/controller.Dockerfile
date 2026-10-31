# Ryu controller of the live network. Python 3.9 because Ryu 4.34 is unmaintained
# and breaks on anything newer (controller/requirements.txt).
FROM python:3.9-slim

RUN pip install --quiet uv
COPY controller/requirements.txt controller/build-constraints.txt /tmp/
RUN uv pip install --system --quiet \
    --build-constraints /tmp/build-constraints.txt -r /tmp/requirements.txt

WORKDIR /app
COPY controller/ controller/

EXPOSE 6653 8080
CMD ["ryu-manager", "--ofp-tcp-listen-port", "6653", "--wsapi-port", "8080", "controller/slicing_controller.py"]
