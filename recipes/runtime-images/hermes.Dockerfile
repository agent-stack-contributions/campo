ARG BASE_IMAGE=nousresearch/hermes-agent
FROM ${BASE_IMAGE} AS base
RUN printf '%s\n' 'zulip==0.9.1 --hash=sha256:37682bad54714a53f9286586a534c2e13217b2bbddf0b4e71c60ef67d43b9043' > /tmp/zulip-requirements.txt \
    && /usr/local/bin/python3 -m pip install --no-cache-dir --no-compile --no-deps --only-binary=:all: --require-hashes --target "$(/opt/hermes/.venv/bin/python -c 'import site; print(site.getsitepackages()[0])')" -r /tmp/zulip-requirements.txt \
    && rm /tmp/zulip-requirements.txt
COPY zulip/ /opt/board/zulip/
RUN mkdir -p /opt/agent-plugins && ln -s /opt/board/zulip /opt/agent-plugins/zulip
COPY LICENSE /usr/share/licenses/hermes-zulip-adapter/LICENSE
COPY --chown=1000:1000 hermes-otel.git/ /opt/vendor/hermes-otel.git/
COPY gateway/ /opt/hermes/gateway/

FROM base AS standing
RUN groupmod -o -g 1000 hermes && usermod -o -u 1000 -g hermes hermes

FROM base AS managed
COPY hermes_cli/ /opt/hermes/hermes_cli/
