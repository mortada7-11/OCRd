# The images of the Compose deployment (deploy/compose.yaml), one target for each kind of service.
# Build from the repository root, or with `docker compose build` in this directory.
#
# Everything is pinned: the base image by digest, Ubuntu's packages by the date of a snapshot of its
# archive, and Python packages by the hashes in deploy/requirements/. Security updates only arrive
# with a new build: see "Update" in docs/deployment.md.

FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09 AS base
ARG UBUNTU_SNAPSHOT=20261223T000000Z
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
# The first update runs without CA certificates, which the image lacks. apt verifies the signature
# of the archive in any case.
# The snapshot server drops connections now and then. Without Error-Mode, apt would go on without the
# package lists that it could not fetch.
RUN printf '%s\n' 'Acquire::Retries "10";' 'APT::Update::Error-Mode "any";' > /etc/apt/apt.conf.d/90ocrd-build \
    && sed -i -E "s#http://(archive|security).ubuntu.com/ubuntu/?#https://snapshot.ubuntu.com/ubuntu/${UBUNTU_SNAPSHOT}#" \
        /etc/apt/sources.list.d/ubuntu.sources \
    && apt-get -o Acquire::https::Verify-Peer=false update \
    && apt-get -o Acquire::https::Verify-Peer=false install -y --no-install-recommends ca-certificates \
    && apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*

# --- Python environments, built apart so that the images hold no pip --------------------------
# Dependencies come before the source, so that a change of the source downloads nothing again.

FROM base AS builder
ENV PIP_NO_CACHE_DIR=1 PIP_RETRIES=10 PIP_TIMEOUT=60 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv \
    && python3 -m venv /opt/build \
    && python3 -m venv --without-pip /opt/ocrd
COPY deploy/requirements/build.txt /build/
RUN /opt/build/bin/pip install --require-hashes -r /build/build.txt

FROM builder AS source
# The wheel carries LICENSE and NOTICE.md into every image, in ocrd_v2-*.dist-info/licenses/.
COPY pyproject.toml LICENSE NOTICE.md /build/ocrd-v2/
COPY src /build/ocrd-v2/src
COPY deploy/healthcheck.py /build/
RUN /opt/build/bin/pip wheel --no-deps --no-build-isolation -w /build/wheels /build/ocrd-v2 \
    && install -m 755 /build/healthcheck.py /build/wheels/ocrd-healthcheck

FROM builder AS service-packages
COPY deploy/requirements/service.txt /build/
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --require-hashes -r /build/service.txt
COPY --from=source /build/wheels /build/wheels
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --no-deps --no-index /build/wheels/*.whl \
    && cp /build/wheels/ocrd-healthcheck /opt/ocrd/bin/

FROM builder AS gpu-worker-packages
COPY deploy/requirements/gpu-worker.txt /build/
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --require-hashes -r /build/gpu-worker.txt
COPY --from=source /build/wheels /build/wheels
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --no-deps --no-index /build/wheels/*.whl \
    && cp /build/wheels/ocrd-healthcheck /opt/ocrd/bin/

# The CUDA build of Paddle is 2.9 GB, and NVIDIA's libraries come on top.
FROM builder AS gpu-worker-cuda-packages
COPY deploy/requirements/gpu-worker-cuda.txt /build/
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --require-hashes -r /build/gpu-worker-cuda.txt
COPY --from=source /build/wheels /build/wheels
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --no-deps --no-index /build/wheels/*.whl \
    && cp /build/wheels/ocrd-healthcheck /opt/ocrd/bin/

FROM builder AS web-packages
COPY deploy/requirements/web.txt /build/
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --require-hashes -r /build/web.txt
COPY --from=source /build/wheels /build/wheels
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --no-deps --no-index /build/wheels/*.whl \
    && cp /build/wheels/ocrd-healthcheck /opt/ocrd/bin/

FROM builder AS mcp-packages
COPY deploy/requirements/mcp.txt /build/
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --require-hashes -r /build/mcp.txt
COPY --from=source /build/wheels /build/wheels
RUN /opt/build/bin/pip --python /opt/ocrd/bin/python install --no-deps --no-index /build/wheels/*.whl \
    && cp /build/wheels/ocrd-healthcheck /opt/ocrd/bin/

# --- images ------------------------------------------------------------------------------------

FROM base AS runtime
ENV PATH=/opt/ocrd/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# New named volumes take the owner of the directory they are mounted on.
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /tmp --shell /usr/sbin/nologin ocrd \
    && install -d -o ocrd -g ocrd -m 700 /var/lib/ocrd /var/lib/ocrd/storage /var/lib/ocrd/web-key
ENTRYPOINT ["ocrd-v2"]

# The API, and the operator commands that set up the database, the bucket and keys.
FROM runtime AS service
COPY --from=service-packages /opt/ocrd /opt/ocrd
USER 10001:10001

# Workers with the CPU role: LibreOffice in bubblewrap, prlimit (util-linux), WeasyPrint's
# libraries, and fonts. Amiri and DejaVu cover Arabic; Liberation and Carlito have the widths of
# Word's usual fonts, so that converted documents keep their line and page breaks.
FROM runtime AS cpu-worker
RUN apt-get update && apt-get install -y --no-install-recommends \
        libreoffice-writer-nogui bubblewrap util-linux \
        libpango-1.0-0 libpangoft2-1.0-0 \
        fonts-hosny-amiri fonts-dejavu-core fonts-liberation fonts-crosextra-carlito \
    && rm -rf /var/lib/apt/lists/* \
    && fc-cache -s
COPY --from=service-packages /opt/ocrd /opt/ocrd
USER 10001:10001

FROM runtime AS paddle-runtime
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0t64 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Workers with the GPU role. They run the layout and overlay models on the CPU, because this is the CPU
# build of Paddle, and send the rest to the vLLM server, which has its own image.
FROM paddle-runtime AS gpu-worker
COPY --from=gpu-worker-packages /opt/ocrd /opt/ocrd
USER 10001:10001

# The same workers with the CUDA build of Paddle, for compose.cuda.yaml. The driver's libraries come
# from the NVIDIA Container Toolkit.
FROM paddle-runtime AS gpu-worker-cuda
COPY --from=gpu-worker-cuda-packages /opt/ocrd /opt/ocrd
USER 10001:10001

FROM runtime AS web
COPY --from=web-packages /opt/ocrd /opt/ocrd
USER 10001:10001

FROM runtime AS mcp
COPY --from=mcp-packages /opt/ocrd /opt/ocrd
USER 10001:10001
