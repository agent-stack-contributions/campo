FROM python:3.12.13-bookworm@sha256:3cd9086bdb30f7c9bc08a3fa621d9842e0d3f6f9291aeb4677e0547817c10b12
# Native Runner copies control files into fresh anonymous volumes on a read-only image.
# The trusted job parent drops the candidate UID and clears its environment.
RUN mkdir -p /run/act /workspace && chmod 0700 /run/act
VOLUME ["/run/act", "/workspace"]
