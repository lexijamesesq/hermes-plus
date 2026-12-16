ARG HERMES=scratch
FROM ghcr.io/astral-sh/uv:0.13.6@sha256:af22a52f5eafef3d78e551599d405c02df61919d18028f0cea8eda93bc9986d0 AS uv
FROM ${HERMES}
COPY --from=uv /uv /usr/local/bin/uv
COPY requirements.txt /tmp/checks.txt
RUN uv pip install --no-cache --only-binary :all: --require-hashes --target /opt/checks -r /tmp/checks.txt
ENV PYTHONPATH=/opt/checks MYPYPATH=/opt/hermes
