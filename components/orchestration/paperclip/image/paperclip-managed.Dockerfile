ARG BASE_IMAGE=ghcr.io/paperclipai/paperclip
FROM ${BASE_IMAGE} AS paperclip
COPY packages/ /app/packages/
COPY hermes-gateway.json /app/campo/hermes-gateway.json
COPY server/ /tmp/managed-profile/
RUN node --input-type=module -e '\
  import {mkdirSync, readFileSync, readdirSync, writeFileSync} from "node:fs"; \
  import {dirname, join} from "node:path"; \
  import {stripTypeScriptTypes} from "node:module"; \
  const source = "/tmp/managed-profile"; \
  for (const path of readdirSync(source, {recursive: true}).filter(path => path.endsWith(".ts"))) { \
    const output = join("/app/server/dist", path.replace(/\.ts$/, ".js")); \
    mkdirSync(dirname(output), {recursive: true}); \
    writeFileSync(output, stripTypeScriptTypes(readFileSync(join(source, path), "utf8"), {mode: "transform"})); \
  }' && rm -r /tmp/managed-profile

FROM paperclip AS reporting-line
COPY ui/ /app/ui/
WORKDIR /app/ui
RUN --network=none NODE_DISABLE_COMPILE_CACHE=1 ./node_modules/.bin/vite build
WORKDIR /app
