# One pinned check environment (CAM-21). The final image adds a single layer,
# /opt/campo-check, to the Hermes base so the OS userland matches the workers.
ARG BASE_IMAGE
FROM ${BASE_IMAGE} AS build
ARG MISE_VERSION
ARG MISE_SHA256
ARG GALAXY_COMMUNITY_DOCKER_SHA256
ARG GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256
ENV MISE_DATA_DIR=/opt/campo-check/mise \
    MISE_CACHE_DIR=/tmp/mise-cache \
    MISE_STATE_DIR=/tmp/mise-state \
    MISE_CONFIG_DIR=/tmp/mise-config \
    MISE_YES=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_COMPILE=1
USER root
WORKDIR /src
COPY mise.toml mise.lock requirements.lock requirements-sandbox.txt requirements-dev.txt requirements.yml package.json package-lock.json ./
# Install mise under /opt/campo-check/bin so the final single-layer image ships it for pre-commit hooks.
RUN set -eu; \
    mkdir -p /opt/campo-check/bin /opt/campo-check/ansible/collections; \
    curl -fsSL -o /opt/campo-check/bin/mise "https://github.com/jdx/mise/releases/download/v${MISE_VERSION}/mise-v${MISE_VERSION}-linux-x64"; \
    echo "${MISE_SHA256}  /opt/campo-check/bin/mise" | sha256sum -c -; \
    chmod 0755 /opt/campo-check/bin/mise; \
    MISE_TRUSTED_CONFIG_PATHS=/src /opt/campo-check/bin/mise install --locked
ENV PATH=/opt/campo-check/mise/shims:${PATH}
RUN set -eu; \
    python -m venv /opt/campo-check/venv; \
    /opt/campo-check/venv/bin/python -m pip install --no-cache-dir --require-hashes -r requirements-sandbox.txt; \
    /opt/campo-check/venv/bin/python -m pip install --no-cache-dir --require-hashes -r requirements.lock -r requirements-dev.txt; \
    npm ci --ignore-scripts; \
    mv node_modules /opt/campo-check/node_modules
# Galaxy pins versions, not hashes: verify each tarball ourselves.
RUN set -eu; \
    fetch() { \
        curl -fsSL -o "/tmp/$1.tar.gz" "https://galaxy.ansible.com/download/$1-$2.tar.gz"; \
        echo "$3  /tmp/$1.tar.gz" | sha256sum -c -; \
        /opt/campo-check/venv/bin/ansible-galaxy collection install "/tmp/$1.tar.gz" -p /opt/campo-check/ansible/collections --no-deps; \
    }; \
    fetch community-docker 5.4.0 "$GALAXY_COMMUNITY_DOCKER_SHA256"; \
    fetch community-library_inventory_filtering_v1 1.1.5 "$GALAXY_LIBRARY_INVENTORY_FILTERING_SHA256"
COPY qualification/check/campo-check /opt/campo-check/bin/campo-check
# The default plain-English Vale settings for `campo-check docs` (CAM-217).
COPY examples/repository/.vale.ini /opt/campo-check/docs/.vale.ini
COPY examples/repository/.vale /opt/campo-check/docs/.vale
RUN set -eu; \
    find /opt/campo-check -type f ! -name '*.pyc' -print0 | sort -z | xargs -0 sha256sum | sed 's#  /opt/campo-check/#  #' > /tmp/MANIFEST; \
    mv /tmp/MANIFEST /opt/campo-check/MANIFEST; \
    chmod -R a+rX,go-w /opt/campo-check

FROM ${BASE_IMAGE} AS check
COPY --from=build /opt/campo-check /opt/campo-check
USER 65534:65534
ENTRYPOINT []
CMD ["/opt/campo-check/bin/campo-check", "--help"]
