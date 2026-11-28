ARG BASE_IMAGE=ghcr.io/paperclipai/paperclip
FROM ${BASE_IMAGE} AS paperclip
COPY packages/ /app/packages/
