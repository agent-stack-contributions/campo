// Run with npm ci --ignore-scripts && node --test run-context.test.mjs.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createServer } from "node:http";
import { test } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const bin = `${import.meta.dirname}/node_modules/.bin`;
const launcher = `${import.meta.dirname}/../../paperclip.mjs`;
const modes = {
  paperclipAddComment: "write",
  paperclipUpdateIssue: "write",
  paperclipGetIssue: "read",
};

test("the CLI loses runId; concurrent gateway comments retain agent and run", async (t) => {
  const runs = [randomUUID(), randomUUID()];
  const api = createServer(async (req, res) => {
    assert.equal(req.url, "/api/issues/CAM-1/comments");
    assert.equal(req.method, "POST");
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const { body, ...extra } = JSON.parse(raw);
    assert.deepEqual(extra, {});
    const createdByRunId = req.headers["x-paperclip-run-id"];
    const authorAgentId =
      req.headers.authorization === "Bearer sample-profile" ? "engineer" : null;
    if (!authorAgentId || runs[Number(body)] !== createdByRunId) {
      res.writeHead(403).end();
      return;
    }
    res.end(JSON.stringify({ body, authorAgentId, createdByRunId }));
  });
  await new Promise((resolve) => api.listen(0, "127.0.0.1", resolve));
  t.after(() => api.close());
  async function connect(stock, suffix) {
    const client = new Client({ name: "test", version: "1" });
    const transport = new StdioClientTransport({
      command: stock ? `${bin}/paperclip-mcp-server` : process.execPath,
      args: stock ? [] : [launcher, JSON.stringify(modes)],
      env: {
        PATH: `${bin}:${process.env.PATH}`,
        PAPERCLIP_API_KEY: "sample-profile",
        PAPERCLIP_API_URL: `http://127.0.0.1:${api.address().port}${suffix}`,
      },
    });
    await client.connect(transport);
    t.after(() => client.close());
    return client;
  }
  async function comment(client, index) {
    const reply = await client.callTool({
      name: "paperclipAddComment",
      arguments: { issueId: "CAM-1", body: String(index), runId: runs[index] },
    });
    return JSON.parse(reply.content[0].text);
  }
  assert.equal((await comment(await connect(true, ""), 0)).status, 403);
  const client = await connect(false, "/api/");
  const { tools } = await client.listTools();
  assert.deepEqual(tools.map((tool) => tool.name).sort(), Object.keys(modes).sort());
  for (const tool of tools) {
    assert.equal(
      tool.inputSchema.required.includes("runId"),
      modes[tool.name] === "write",
    );
  }
  await Promise.all(
    runs.map(async (createdByRunId, index) => {
      assert.deepEqual(await comment(client, index), {
        body: String(index),
        authorAgentId: "engineer",
        createdByRunId,
      });
    }),
  );
});

for (const url of ["http://api/", "http://api/api/"]) {
  test(`launcher preserves the hostname in ${url}`, async (t) => {
    const client = new Client({ name: "test", version: "1" });
    const capture =
      "globalThis.fetch = async url => Response.json({ url: String(url) });";
    await client.connect(
      new StdioClientTransport({
        command: process.execPath,
        args: [
          "--import",
          `data:text/javascript,${encodeURIComponent(capture)}`,
          launcher,
          JSON.stringify(modes),
        ],
        env: {
          PATH: `${bin}:${process.env.PATH}`,
          PAPERCLIP_API_KEY: "sample",
          PAPERCLIP_API_URL: url,
        },
      }),
    );
    t.after(() => client.close());
    const reply = await client.callTool({
      name: "paperclipGetIssue",
      arguments: { issueId: "CAM-1" },
    });
    assert.equal(JSON.parse(reply.content[0].text).url, "http://api/api/issues/CAM-1");
  });
}

test("launcher enforces a process-bound PAPERCLIP_RUN_ID", async (t) => {
  const boundRun = randomUUID();
  const otherRun = randomUUID();
  const api = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const { body } = JSON.parse(raw);
    const createdByRunId = req.headers["x-paperclip-run-id"];
    res.end(JSON.stringify({ body, createdByRunId }));
  });
  await new Promise((resolve) => api.listen(0, "127.0.0.1", resolve));
  t.after(() => api.close());
  const client = new Client({ name: "test", version: "1" });
  await client.connect(
    new StdioClientTransport({
      command: process.execPath,
      args: [launcher, JSON.stringify(modes)],
      env: {
        PATH: `${bin}:${process.env.PATH}`,
        PAPERCLIP_API_KEY: "sample-profile",
        PAPERCLIP_API_URL: `http://127.0.0.1:${api.address().port}/api`,
        PAPERCLIP_RUN_ID: boundRun,
      },
    }),
  );
  t.after(() => client.close());
  const ok = await client.callTool({
    name: "paperclipAddComment",
    arguments: { issueId: "CAM-1", body: "match", runId: boundRun },
  });
  assert.equal(ok.isError, undefined);
  assert.deepEqual(JSON.parse(ok.content[0].text), {
    body: "match",
    createdByRunId: boundRun,
  });
  const mismatch = await client.callTool({
    name: "paperclipAddComment",
    arguments: { issueId: "CAM-1", body: "mismatch", runId: otherRun },
  });
  assert.equal(mismatch.isError, true);
  assert.match(mismatch.content[0].text, /conflicts with the process-bound run/);
});
