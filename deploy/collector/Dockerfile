# Central collector. Build from the repository root:
#   docker build -f deploy/collector/Dockerfile -t bifrost-collector:dev .
# Pinned by digest so a rebuild is reproducible. Refresh: docker pull python:3.12-slim,
# then docker inspect --format '{{index .RepoDigests 0}}' python:3.12-slim
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

# Only the package and its metadata: no tests, no training data, no history.
# README.md, LICENSE and NOTICE are read by pyproject.toml at build time.
WORKDIR /src
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY mcp_bifrost ./mcp_bifrost
RUN pip install --no-cache-dir . && rm -rf /src

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin collector \
 && mkdir /data && chown 10001:10001 /data && chmod 700 /data
USER 10001
WORKDIR /data
VOLUME /data
EXPOSE 8797

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8797/healthz', timeout=3).status == 200 else 1)"

CMD ["mcp-bifrost-collector", "serve", "--host", "0.0.0.0", "--port", "8797", "--store", "/data"]
