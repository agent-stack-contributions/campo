// The pinned npm CLI reads one run ID at startup. A Hermes gateway serves
// overlapping runs, so bind a new upstream client only for the current write.
import { existsSync, realpathSync } from "node:fs";
import { createRequire } from "node:module";
import { delimiter, join } from "node:path";
import { pathToFileURL } from "node:url";

// Resolve the npm installation behind the same CLI on hosts and in the image.
const bin = process.env.PATH.split(delimiter)
  .map((dir) => join(dir, "paperclip-mcp-server"))
  .find(existsSync);
if (!bin) throw new Error("Install the pinned paperclip-mcp-server on PATH");
const entry = pathToFileURL(realpathSync(bin));
const require = createRequire(entry);
const { createPaperclipMcpServer } = await import(new URL("index.js", entry));
const { McpServer } = require("@modelcontextprotocol/sdk/server/mcp.js");
const { StdioServerTransport } = require("@modelcontextprotocol/sdk/server/stdio.js");
const { z } = require("zod");

// The pinned CLI tests the whole string, so it mistakes host api for path /api.
const api = new URL(process.env.PAPERCLIP_API_URL);
const path = api.pathname.replace(/\/+$/, "");
api.pathname = path.endsWith("/api") ? path : `${path}/api`;
process.env.PAPERCLIP_API_URL = api.href;
const { tools, client } = createPaperclipMcpServer();
const server = new McpServer({ name: "paperclip", version: "1.0.0" });
const modes = JSON.parse(process.argv[2]);
for (const { name, description, schema, execute } of tools) {
  const mode = modes[name];
  if (mode !== "read" && mode !== "write") continue;
  if (mode === "read") {
    server.registerTool(name, { description, inputSchema: schema.shape }, execute);
    continue;
  }
  const runId = z.guid().describe("Run ID from the current Paperclip assignment");
  server.registerTool(
    name,
    { description, inputSchema: { ...schema.shape, runId } },
    async ({ runId, ...args }) => {
      if (client.config.runId && client.config.runId !== runId) {
        throw new Error("Run ID conflicts with the process-bound run");
      }
      const scoped = createPaperclipMcpServer({ ...client.config, runId });
      return scoped.tools.find((tool) => tool.name === name).execute(args);
    },
  );
}
await server.connect(new StdioServerTransport());
