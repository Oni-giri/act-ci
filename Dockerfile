# syntax=docker/dockerfile:1

# The React admin app. Built once on the build machine's platform (the output is the same for
# every architecture), so Node never runs under emulation and never reaches the final image.
FROM --platform=$BUILDPLATFORM node:24-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
RUN npm ci
COPY frontend/ ./
# The app bundles Omakase's CSS and fonts from the server's copy (frontend/src/main.tsx imports
# ../../src/act_ci/static/omakase/css/omakase.css), at the same place relative to /frontend.
COPY src/act_ci/static/omakase/css /src/act_ci/static/omakase/css
COPY src/act_ci/static/omakase/fonts /src/act_ci/static/omakase/fonts
RUN npm run build

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ARG TARGETARCH

# Pinned nektos/act v0.2.98 and static Docker CLI v27.5.1 with verified SHA-256 digests
ENV ACT_VERSION=0.2.98 \
    ACT_SHA256_AMD64=d3344bd0810c04b000d2444030b08c90ab9fbf905bbe2c3e26298be00c620d65 \
    ACT_SHA256_ARM64=a30ba1a1582cb93810c77f743415cac33c16f60fc288116a8e0943144b6a6a4f \
    DOCKER_CLI_VERSION=27.5.1 \
    DOCKER_CLI_SHA256_AMD64=4f798b3ee1e0140eab5bf30b0edc4e84f4cdb53255a429dc3bbae9524845d640 \
    DOCKER_CLI_SHA256_ARM64=e6b53725a73763ab3f988c73f8772eaed429754c1a579db5ff11f21990fd1817

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      git \
      openssh-client \
      tini \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) \
        ACT_ARCH="Linux_x86_64"; \
        ACT_SHA="${ACT_SHA256_AMD64}"; \
        DOCKER_ARCH="x86_64"; \
        DOCKER_SHA="${DOCKER_CLI_SHA256_AMD64}"; \
        ;; \
      arm64) \
        ACT_ARCH="Linux_arm64"; \
        ACT_SHA="${ACT_SHA256_ARM64}"; \
        DOCKER_ARCH="aarch64"; \
        DOCKER_SHA="${DOCKER_CLI_SHA256_ARM64}"; \
        ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/nektos/act/releases/download/v${ACT_VERSION}/act_${ACT_ARCH}.tar.gz" -o /tmp/act.tar.gz; \
    echo "${ACT_SHA}  /tmp/act.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/act.tar.gz -C /usr/local/bin act; \
    chmod +x /usr/local/bin/act; \
    rm -f /tmp/act.tar.gz; \
    curl -fsSL "https://download.docker.com/linux/static/stable/${DOCKER_ARCH}/docker-${DOCKER_CLI_VERSION}.tgz" -o /tmp/docker.tgz; \
    echo "${DOCKER_SHA}  /tmp/docker.tgz" | sha256sum -c -; \
    tar -xzf /tmp/docker.tgz --strip-components=1 -C /usr/local/bin docker/docker; \
    chmod +x /usr/local/bin/docker; \
    rm -f /tmp/docker.tgz; \
    act --version; \
    docker --version

RUN groupadd -g 1000 actci && useradd -m -u 1000 -g 1000 -s /bin/sh actci

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
# Before `pip install .`, so the package includes the app (static/app/**).
COPY --from=frontend /frontend/dist ./src/act_ci/static/app

# The installed package must hold a complete web interface build (entry, first-load files, and
# routes matching the server's page URLs); this fails the image build otherwise, on every platform.
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir . && \
    python -c "from act_ci.spa import check_packaged_build; check_packaged_build()" && \
    mkdir -p /data /var/run/dind /var/run/actci-cache && \
    chown -R actci:actci /app /data /var/run/dind /var/run/actci-cache

ENV ACT_CI_DATA_DIR=/data \
    ACT_CI_HOST=0.0.0.0 \
    ACT_CI_PORT=8080 \
    ACT_CI_DOCKER_HOST=unix:///var/run/dind/docker.sock

EXPOSE 8080
USER 1000:1000

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["act-ci"]
