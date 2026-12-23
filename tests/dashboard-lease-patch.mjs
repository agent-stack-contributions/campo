import assert from "node:assert/strict";
import { mkdtempSync, readFileSync } from "node:fs";
import { createServer } from "node:net";
import { stripTypeScriptTypes } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";

const [sourceTs] = process.argv.slice(2);
const source = readFileSync(sourceTs, "utf8");
const leaseMatch = source.match(/function dashboardLease\([\s\S]*?\n}/);
assert(leaseMatch, "dashboardLease not found in patched hermes-gateway-lifecycle.ts");
const reconcileMatch = source.match(
  /export async function reconcileManagedHermesGateway\([\s\S]*?\n}/,
);
assert(reconcileMatch, "reconcileManagedHermesGateway not found");

const { createConnection } = await import("node:net");
const buildLease = (timeoutMs) =>
  new Function(
    "createConnection",
    "capacityTimeoutMs",
    `${stripTypeScriptTypes(leaseMatch[0])}\nreturn dashboardLease;`,
  )(createConnection, () => timeoutMs);

const work = mkdtempSync(join(tmpdir(), "dashboard-lease-"));
const sock = join(work, "capacity.sock");
process.env.PAPERCLIP_HERMES_CAPACITY_SOCKET = sock;

const listen = async (handler) => {
  const sockets = new Set();
  const server = createServer((conn) => {
    sockets.add(conn);
    conn.once("close", () => sockets.delete(conn));
    handler(conn);
  });
  await new Promise((resolve) => server.listen(sock, resolve));
  return async () => {
    for (const s of sockets) s.destroy();
    await new Promise((resolve) => server.close(resolve));
  };
};

// 1. Missing socket path resolves undefined without connecting.
delete process.env.PAPERCLIP_HERMES_CAPACITY_SOCKET;
assert.equal(await buildLease(500)(18643), undefined);
process.env.PAPERCLIP_HERMES_CAPACITY_SOCKET = sock;

// 2. Ready reply (single write) holds the lease socket open until destroyed.
{
  const seen = [];
  let closed = 0;
  const close = await listen((conn) => {
    conn.setEncoding("utf8");
    conn.on("data", (d) => {
      seen.push(d);
      conn.write("ready\n");
    });
    conn.once("close", () => {
      closed += 1;
    });
  });
  try {
    const lease = await buildLease(1000)(18643);
    assert(lease, "expected live lease socket on ready\\n");
    assert.deepEqual(seen, ["admin 18643\n"]);
    lease.destroy();
    await new Promise((resolve) => setTimeout(resolve, 30));
    assert.equal(closed, 1);
  } finally {
    await close();
  }
}

// 3. Chunked reply ("rea" then "dy\n") still acquires the lease.
{
  const close = await listen((conn) => {
    conn.once("data", () => {
      conn.write("rea");
      setTimeout(() => conn.write("dy\n"), 20);
    });
  });
  try {
    const lease = await buildLease(1000)(18645);
    assert(lease, "expected live lease socket on chunked ready\\n");
    lease.destroy();
  } finally {
    await close();
  }
}

// 4. Legacy "unavailable\n" reply falls back cleanly to undefined.
{
  const close = await listen((conn) => {
    conn.once("data", () => conn.write("unavailable\n"));
  });
  try {
    assert.equal(await buildLease(1000)(18647), undefined);
  } finally {
    await close();
  }
}

// 5. Timeout and connect error resolve undefined without throwing.
{
  const close = await listen(() => {
    // Hold open with no reply to trigger socket timeout.
  });
  try {
    assert.equal(await buildLease(60)(18649), undefined);
  } finally {
    await close();
  }
  assert.equal(await buildLease(200)(18651), undefined);
}

// 6. reconcileManagedHermesGateway rechecks the binding under the DB lock and
// destroys the lease both on normal return and when the transaction throws.
const runReconcile = async ({ lockUrl, txError }) => {
  let destroyed = 0;
  let prepared = 0;
  const fakeDb = {
    select() {
      return {
        from() {
          return {
            async where() {
              return [
                {
                  type: "hermes_gateway",
                  config: {
                    managedProfile: true,
                    apiBaseUrl: "http://127.0.0.1:18642/p/agent",
                  },
                },
              ];
            },
          };
        },
      };
    },
    async transaction(fn) {
      if (txError) throw txError;
      return fn(fakeDb);
    },
  };
  const fn = new Function(
    "agents",
    "and",
    "eq",
    "loadManagedHermesPolicy",
    "reserveConnection",
    "dashboardLease",
    "origin",
    "lockedAgent",
    "adminForBinding",
    "retireProfile",
    "prepareProfile",
    `${stripTypeScriptTypes(reconcileMatch[0].replace(/^export /, ""))}\nreturn reconcileManagedHermesGateway;`,
  )(
    { adapterType: "t", adapterConfig: "c", companyId: "co", id: "id" },
    () => ({}),
    () => ({}),
    async () => ({
      policy: {
        slots: [{ port: 18642, adminUrl: "http://127.0.0.1:18643" }],
      },
    }),
    async () => true,
    async () => ({
      destroy() {
        destroyed += 1;
      },
    }),
    (u) => new URL(u),
    async () => ({ adapterConfig: { apiBaseUrl: lockUrl } }),
    async () => ({}),
    async () => "retired",
    async () => {
      prepared += 1;
      return "prepared";
    },
  );
  const snapshot = {
    companyId: "c1",
    id: "a1",
    lifecycleState: "preparing",
  };
  let caught = null;
  let result = null;
  try {
    result = await fn(fakeDb, snapshot);
  } catch (err) {
    caught = err;
  }
  return { result, caught, destroyed, prepared };
};

const changed = await runReconcile({
  lockUrl: "http://127.0.0.1:18644/p/agent",
});
assert.equal(changed.result, "pending");
assert.equal(changed.prepared, 0);
assert.equal(changed.destroyed, 1);

const ok = await runReconcile({
  lockUrl: "http://127.0.0.1:18642/p/agent",
});
assert.equal(ok.result, "prepared");
assert.equal(ok.prepared, 1);
assert.equal(ok.destroyed, 1);

const boom = await runReconcile({
  lockUrl: "http://127.0.0.1:18642/p/agent",
  txError: new Error("tx boom"),
});
assert.equal(boom.caught?.message, "tx boom");
assert.equal(boom.destroyed, 1);

console.log("dashboard lease patch probes passed");
