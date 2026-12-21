import assert from "node:assert/strict";
import { once } from "node:events";
import { stripTypeScriptTypes } from "node:module";
import { createConnection, createServer } from "node:net";
import { setTimeout as delay } from "node:timers/promises";

const ts = process.env.LIFECYCLE_TS;
const source = stripTypeScriptTypes(
  [
    ts.slice(
      ts.indexOf("const DEFAULT_CAPACITY_TIMEOUT_MS"),
      ts.indexOf("function addRuntime"),
    ),
    ts.slice(
      ts.indexOf("function dashboardLease"),
      ts.indexOf("async function adminForBinding"),
    ),
    ts.slice(
      ts.indexOf("export async function reconcileManagedHermesGateway") +
        "export ".length,
    ),
  ].join("\n"),
);
const policy = { slots: [{ port: 18642, adminUrl: "http://localhost:18643" }] };
const config = { managedProfile: true, apiBaseUrl: "http://localhost:18642/p/example" };
const server = createServer();
const path = `\0campo-test-${process.pid}`;
server.listen(path);
await once(server, "listening");
const env = {
  PAPERCLIP_HERMES_CAPACITY_SOCKET: path,
  PAPERCLIP_HERMES_CAPACITY_TIMEOUT_MS: "30000",
};

for (const scenario of ["success", "rollback", "changed", "legacy"]) {
  const legacy = scenario === "legacy";
  const changed = scenario === "changed";
  const calls = [];
  let peer, client;
  function checkLease() {
    if (!legacy) {
      assert.equal(peer.destroyed, false);
      assert.equal(client.destroyed, false);
      // After ready, profile traffic uses HTTP. Leaving the handshake timer
      // armed would release a quiet Dashboard mid-transaction. Rerun
      // test_paperclip_reconciliation_lease before changing setTimeout(0).
      assert.equal(client.timeout, 0);
    }
  }
  const db = {
    select: () => ({
      from: () => ({ where: () => [{ type: "hermes_gateway", config }] }),
    }),
    async transaction(work) {
      checkLease();
      const result = await work(this);
      await delay(10);
      checkLease();
      if (scenario === "rollback") throw new Error("commit failed");
      return result;
    },
  };
  const dependencies = {
    process: { env },
    agents: {},
    eq() {},
    and() {},
    origin: (value) => new URL(value),
    createConnection: (path) => (client = createConnection(path)),
    loadManagedHermesPolicy: async () => ({ policy }),
    reserveConnection: async () => true,
    lockedAgent: async () => ({ adapterConfig: changed ? {} : config }),
    adminForBinding: async () => {
      calls.push("admin");
      return {};
    },
    async prepareProfile() {
      calls.push("prepare");
      await delay(10);
      checkLease();
      return "complete";
    },
  };
  const reconcile = new Function(
    ...Object.keys(dependencies),
    source + "; return reconcileManagedHermesGateway;",
  )(...Object.values(dependencies));
  const connected = once(server, "connection");
  const result = reconcile(db, { lifecycleState: "preparing" });
  [peer] = await connected;
  let request = "";
  while (!request.includes("\n")) request += (await once(peer, "data"))[0];
  assert.equal(request, "admin 18643\n");
  const closed = once(peer, "close");
  peer.write(legacy ? "unavailable\n" : "ready\n");
  if (scenario === "rollback") await assert.rejects(result, /commit failed/);
  else assert.equal(await result, changed ? "pending" : "complete");
  assert.deepEqual(calls, changed ? [] : ["admin", "prepare"]);
  await closed;
}
server.close();
