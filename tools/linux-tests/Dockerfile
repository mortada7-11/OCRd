# Runs the test suite on Linux, including the tests that need LibreOffice,
# bubblewrap, prlimit, /proc, veraPDF, promtool or an
# S3-compatible server. Build from the repository root:
#
#   docker build -f tools/linux-tests/Dockerfile -t ocrd-linux-tests .
#   docker run --rm --security-opt seccomp=unconfined -v "${PWD}:/src:ro" ocrd-linux-tests [pytest args]
#
# Docker's default seccomp profile stops bubblewrap creating its namespaces. On
# hosts that enforce AppArmor (e.g. Ubuntu), also pass --security-opt apparmor=unconfined.
# The repository is mounted read-only and copied, so nothing is written back.
# Rebuild after changing dependencies in pyproject.toml.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv \
        libreoffice-writer-nogui bubblewrap util-linux \
        libpango-1.0-0 libpangoft2-1.0-0 fonts-hosny-amiri fonts-dejavu-core \
        default-jre-headless curl unzip ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# veraPDF CLI, installed headlessly to /opt/verapdf.
COPY tools/linux-tests/verapdf-auto-install.xml /tmp/verapdf/auto-install.xml
RUN cd /tmp/verapdf \
    && curl -fsSL -o installer.zip https://software.verapdf.org/releases/verapdf-installer.zip \
    && unzip -q installer.zip \
    && sed -i 's/\r$//' auto-install.xml \
    && java -jar verapdf-greenfield-*/verapdf-izpack-installer-*.jar auto-install.xml \
    && ln -s /opt/verapdf/verapdf /usr/local/bin/verapdf \
    && rm -rf /tmp/verapdf

# RustFS, the S3-compatible server that the storage tests start. Keep the version in step
# with tools/setup-wsl.sh and eval/agents/dev-environment.md.
COPY --from=rustfs/rustfs:1.1.0@sha256:2b7ab5b97481d4670de29826b09999ec809ad94e1825cec39642023477742620 \
    /usr/bin/rustfs /usr/local/bin/rustfs

# promtool, which the tests of the alerts run. Keep the version in step with tools/setup-wsl.sh
# and observability/README.md.
COPY --from=prom/prometheus:v3.17.0@sha256:a6f2ddb4d32d78318cb4b13444db5bc15121785be19b74599ae1067a9a20761c \
    /bin/promtool /usr/local/bin/promtool

# Python dependencies from pyproject.toml: core plus the api, web, mcp, s3, postgres and dev extras,
# minus dev's reference to the project itself.
COPY pyproject.toml /tmp/pyproject.toml
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/python -c "import tomllib; p = tomllib.load(open('/tmp/pyproject.toml', 'rb'))['project']; x = p['optional-dependencies']; print('\n'.join(r for r in p['dependencies'] + x['api'] + x['web'] + x['mcp'] + x['s3'] + x['postgres'] + x['dev'] if not r.startswith(p['name'])))" > /tmp/requirements.txt \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt setuptools

COPY tools/linux-tests/entrypoint.sh /usr/local/bin/ocrd-linux-tests
RUN sed -i 's/\r$//' /usr/local/bin/ocrd-linux-tests && chmod +x /usr/local/bin/ocrd-linux-tests \
    && mkdir /work && chown -R ubuntu:ubuntu /work /opt/venv

# Parsers run unprivileged (spec: "Security/isolation"); so do the tests.
USER ubuntu
ENTRYPOINT ["/usr/local/bin/ocrd-linux-tests"]
