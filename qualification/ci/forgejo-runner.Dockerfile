# npm for the network lane: a JavaScript project's locked packages are downloaded here.
# Keep this version equal to `node` in mise.toml, which the offline check image installs,
# so the npm that fills the cache is the npm that reads it.
FROM node:24.11.1-bookworm-slim@sha256:48abc13a19400ca3985071e287bd405a1d99306770eb81d61202fb6b65cf0b57 AS node

FROM python:3.12.13-bookworm@sha256:3cd9086bdb30f7c9bc08a3fa621d9842e0d3f6f9291aeb4677e0547817c10b12
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm
# Native Runner copies control files into fresh anonymous volumes on a read-only image.
# The trusted job parent drops the candidate UID and clears its environment.
RUN mkdir -p /run/act /workspace && chmod 0700 /run/act
VOLUME ["/run/act", "/workspace"]
