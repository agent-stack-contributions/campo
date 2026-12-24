import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { createServer as createHttpServer } from "node:http";
import { stripTypeScriptTypes } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const [executeTs, adapterTs, serverTs, capacityTs] = process.argv.slice(2);
const work = mkdtempSync(join(tmpdir(), "parking-probe-"));
process.chdir(work);
const writeModule = (name, source) => {
  const path = join(work, name);
  writeFileSync(path, stripTypeScriptTypes(source));
  return import(pathToFileURL(path).href);
};

const {
  beginHermesWorkerDispatch,
  endHermesWorkerDispatch,
  waitForHermesWorkerHealth,
} = await writeModule("adapter.mjs", readFileSync(adapterTs, "utf8"));
const { requestHermesCapacity } = await writeModule(
  "capacity.mjs",
  readFileSync(capacityTs, "utf8"),
);

// The execute patch's port extraction is pure; strip types and run the exact function.
const executeSource = readFileSync(executeTs, "utf8");
const portFunction = executeSource.match(/function workerParkingPort\([\s\S]*?\n}/);
assert(portFunction, "workerParkingPort not found in patched execute.ts");
const workerParkingPort = new Function(
  `${stripTypeScriptTypes(portFunction[0])}\nreturn workerParkingPort;`,
)();
assert.equal(
  workerParkingPort({
    managedProfile: true,
    apiBaseUrl: "http://127.0.0.1:18642/path",
  }),
  18642,
);
assert.equal(
  workerParkingPort({
    managedProfile: true,
    url: "http://127.0.0.1:18643",
  }),
  18643,
);
for (const config of [
  {},
  { apiBaseUrl: "http://127.0.0.1:18642" },
  { managedProfile: false, apiBaseUrl: "http://127.0.0.1:18642" },
  { managedProfile: "true", apiBaseUrl: "http://127.0.0.1:18642" },
  { expectedProfile: "paperclip-agent_1", apiBaseUrl: "http://127.0.0.1:18642" },
  { managedProfile: true },
  { managedProfile: true, apiBaseUrl: 12 },
  { managedProfile: true, apiBaseUrl: "not a url" },
  { managedProfile: true, apiBaseUrl: "http://127.0.0.1" },
  { managedProfile: true, apiBaseUrl: "http://127.0.0.1:0" },
  { managedProfile: true, apiBaseUrl: "http://127.0.0.1:65536" },
]) {
  assert.equal(workerParkingPort(config), null, JSON.stringify(config));
}

let serverSource = readFileSync(serverTs, "utf8");
serverSource = serverSource
  .replace(/^import .*\n/gm, "")
  .replace(/export interface HermesWorkerParkingState[\s\S]*?\n}\n/, "");
const serverPrelude = `
import { readFile } from "node:fs/promises";
import { requestHermesCapacity } from "./capacity.mjs";
const logs = [];
const and = (...parts) => ({ and: parts });
const eq = (column, value) => ({ column, value });
const isNull = (column) => ({ isNull: column });
const sql = (strings, ...values) => ({ text: strings.join("?"), values });
const agents = { id: "agents.id", adapterType: "agents.adapterType", adapterConfig: "agents.adapterConfig", lifecycleState: "agents.lifecycleState", lifecycleOperation: "agents.lifecycleOperation" };
const agentWakeupRequests = { agentId: "wakeup.agentId", createdAt: "wakeup.createdAt", id: "wakeup.id", finishedAt: "wakeup.finishedAt" };
const heartbeatRuns = { agentId: "run.agentId", createdAt: "run.createdAt", id: "run.id", finishedAt: "run.finishedAt" };
const logger = { warn: (...args) => { logs.push(args); } };
export const __probe = { logs };
`;
await writeModule("server.mjs", serverPrelude + serverSource);
const {
  loadWorkerParkingPolicy,
  sweepHermesWorkerParking,
  workerParkingState,
  __probe,
} = await import(pathToFileURL(join(work, "server.mjs")).href);

const policyFile = join(work, "hermes-parking.json");
process.env.PAPERCLIP_HERMES_PARKING_FILE = policyFile;
const policy = (value) => writeFileSync(policyFile, JSON.stringify(value));
const available = { enabled: true, pinned_ports: [] };
const state = () => {
  delete globalThis.__paperclipHermesWorkerParking;
  return () => globalThis.__paperclipHermesWorkerParking;
};
const resetState = () => {
  delete globalThis.__paperclipHermesWorkerParking;
};

// Missing and malformed policies disable dispatch without contacting a socket.
delete process.env.PAPERCLIP_HERMES_CAPACITY_SOCKET;
assert.equal(await beginHermesWorkerDispatch(18642), false);
for (const bad of [
  null,
  [],
  { enabled: "true", pinned_ports: [] },
  { enabled: true },
  { enabled: true, pinned_ports: "all" },
  { enabled: true, pinned_ports: [0] },
  { enabled: true, pinned_ports: [65536] },
  { enabled: true, pinned_ports: [18642, 18642] },
  { enabled: true, pinned_ports: [18642.5] },
  { enabled: true, pinned_ports: [], warm: -1 },
  { enabled: true, pinned_ports: [], warm: 1025 },
  { enabled: true, pinned_ports: [], warm: 1.5 },
  { enabled: true, pinned_ports: [], idle_minutes: 0 },
  { enabled: true, pinned_ports: [], idle_minutes: -1 },
  { enabled: true, pinned_ports: [], idle_minutes: 10081 },
  { enabled: true, pinned_ports: [], idle_minutes: "15" },
  { enabled: true, pinned_ports: Array.from({ length: 1025 }, (_, i) => i + 1) },
]) {
  const bytes = JSON.stringify(bad);
  writeFileSync(policyFile, bytes);
  if (bad && typeof bad === "object" && bad.enabled === false) continue;
  assert.equal(await beginHermesWorkerDispatch(18642), false, bytes);
  if (bad && typeof bad === "object" && bad.enabled === true) {
    assert.equal(await loadWorkerParkingPolicy(), null, bytes);
  }
}
policy(available);
const readState = state();
await assert.rejects(
  beginHermesWorkerDispatch(18642),
  /capacity socket is not configured/,
);
assert.equal(readState().active[18642], 0);

// One real Unix socket checks the adapter wire format, active counts, failures and bounds.
const socketPath = "capacity.sock";
const commands = [];
let reply = "ready\n";
const connections = new Set();
const server = createServer({ allowHalfOpen: true }, (connection) => {
  connections.add(connection);
  connection.on("close", () => connections.delete(connection));
  let data = "";
  connection.setEncoding("utf8");
  connection.on("data", (chunk) => {
    data += chunk;
    if (!data.endsWith("\n")) return;
    commands.push(data);
    if (reply === "hang") return;
    connection.end(reply);
  });
});
await new Promise((resolve) => server.listen(socketPath, resolve));
try {
  process.env.PAPERCLIP_HERMES_CAPACITY_SOCKET = socketPath;
  const reset = state();
  assert.equal(await beginHermesWorkerDispatch(18642), true);
  assert.deepEqual(commands, ["ensure 18642\n"]);
  assert.equal(reset().active[18642], 1);
  assert.equal(await beginHermesWorkerDispatch(18642), true);
  assert.equal(reset().active[18642], 2);
  endHermesWorkerDispatch(18642);
  endHermesWorkerDispatch(18642);
  endHermesWorkerDispatch(18642);
  assert.equal(reset().active[18642], 0);
  assert.equal(typeof reset().idleSince[18642], "number");

  reply = "unavailable\n";
  await assert.rejects(beginHermesWorkerDispatch(18643), /could not ensure/);
  assert.equal(reset().active[18643], 0);
  assert.equal(typeof reset().idleSince[18643], "number");

  reply = "x".repeat(40);
  await assert.rejects(
    beginHermesWorkerDispatch(18644),
    /Invalid Hermes capacity response/,
  );
  assert.equal(reset().active[18644], 0);

  reply = "hang";
  await assert.rejects(
    requestHermesCapacity(socketPath, "park 10001", 25),
    /Timed out/,
  );
  reply = "x".repeat(40);
  await assert.rejects(
    requestHermesCapacity(socketPath, "park 10001", 2_000),
    /Invalid Hermes capacity response/,
  );
  reply = "ready\n";
  const order = [];
  reset().parking[18645] = new Promise((resolve) =>
    setTimeout(() => {
      order.push("park settled");
      resolve();
    }, 40),
  );
  const begin = beginHermesWorkerDispatch(18645).then((value) => {
    order.push("ensure resolved");
    return value;
  });
  assert.equal(await begin, true);
  assert.deepEqual(order, ["park settled", "ensure resolved"]);
  assert.equal(commands.at(-1), "ensure 18645\n");

  const failedPark = Promise.reject(new Error("park failed"));
  failedPark.catch(() => undefined);
  reset().parking[18646] = failedPark;
  assert.equal(await beginHermesWorkerDispatch(18646), true);
  assert.equal(reset().active[18646], 1);
  assert.equal(commands.at(-1), "ensure 18646\n");

  // A present parking file still ensures a parked worker when enabled is false.
  policy({ enabled: false, pinned_ports: [] });
  assert.equal(await beginHermesWorkerDispatch(18647), true);
  assert.equal(commands.at(-1), "ensure 18647\n");
  endHermesWorkerDispatch(18647);
} finally {
  for (const connection of connections) connection.destroy();
  await new Promise((resolve) => server.close(resolve));
}

// Server policy defaults and bounds match the adapter. Unknown fields are ignored.
policy(available);
assert.deepEqual(await loadWorkerParkingPolicy(), {
  enabled: true,
  pinnedPorts: [],
  warm: 4,
  idleMs: 900_000,
});
policy({
  enabled: true,
  pinned_ports: [10001],
  warm: 0,
  idle_minutes: 10_080,
  comment: "ignored",
});
assert.deepEqual(await loadWorkerParkingPolicy(), {
  enabled: true,
  pinnedPorts: [10001],
  warm: 0,
  idleMs: 604_800_000,
});
for (const bad of [
  { enabled: true, pinned_ports: [], warm: 1025 },
  { enabled: true, pinned_ports: [], idle_minutes: 0 },
  { enabled: true, pinned_ports: [70000] },
  { enabled: false, pinned_ports: [] },
]) {
  policy(bad);
  assert.equal(await loadWorkerParkingPolicy(), null);
  if (bad.enabled !== false)
    assert.equal(await beginHermesWorkerDispatch(18642), false);
}

// Sweep: warm pool, pinned ports, local and DB work, malformed workers and retries.
const settle = async (parkingState) => {
  await Promise.all(Object.values(parkingState.parking));
};
const now = 1_800_000_000_000;
const dbState = {
  rows: [],
  activity: {},
  active: {},
  readAgentsError: false,
  selects: 0,
};
const findAgent = (cond) => {
  const visit = (node) => {
    if (!node || typeof node !== "object") return undefined;
    if (node.column === "wakeup.agentId" || node.column === "run.agentId")
      return node.value;
    for (const value of Object.values(node)) {
      const found = visit(value);
      if (found !== undefined) return found;
    }
    return undefined;
  };
  return visit(cond);
};
const query = (fields, table, cond) => {
  if (fields.adapterConfig !== undefined) {
    if (dbState.readAgentsError) throw new Error("database unavailable");
    return dbState.rows;
  }
  const agentId = findAgent(cond);
  if (fields.at !== undefined) {
    const times = dbState.activity[agentId] ?? {};
    return [
      {
        at:
          table.agentId === "run.agentId"
            ? (times.run ?? null)
            : (times.wakeup ?? null),
      },
    ];
  }
  if (fields.id !== undefined) {
    const active = dbState.active[agentId] ?? {};
    if (table.agentId === "wakeup.agentId")
      return active.wakeup ? [{ id: "wakeup-1" }] : [];
    return active.run ? [{ id: "run-1" }] : [];
  }
  throw new Error("unexpected query");
};
const db = {
  select(fields) {
    dbState.selects += 1;
    let table;
    let cond;
    const builder = {
      from(value) {
        table = value;
        return builder;
      },
      where(value) {
        cond = value;
        return builder;
      },
      limit() {
        return builder;
      },
      then(resolve, reject) {
        try {
          resolve(query(fields, table, cond));
        } catch (error) {
          reject(error);
        }
        return Promise.resolve();
      },
    };
    return builder;
  },
};
let localState;
const worker = (id, port, extra = {}, rowExtra = {}) => ({
  id,
  adapterType: "hermes_gateway",
  lifecycleState: "ready",
  ...rowExtra,
  adapterConfig: {
    managedProfile: true,
    apiBaseUrl: `http://127.0.0.1:${port}/p`,
    ...extra,
  },
});
const hoursAgo = (hours) => new Date(now - hours * 3_600_000).toISOString();
dbState.rows = [
  worker("pinned", 10001),
  worker("local", 10002),
  worker("queued", 10003),
  worker("recent", 10004),
  worker("old1", 10005),
  worker("old2", 10006),
  worker("wrong", 10007, { managedProfile: false }),
  worker("badurl", 10008, { apiBaseUrl: "not a url" }),
  worker("runbusy", 10009),
  worker("pending", 10010, {}, { lifecycleState: "provisioning" }),
];
dbState.activity = {
  pinned: { run: hoursAgo(9) },
  local: { run: hoursAgo(9) },
  queued: { run: hoursAgo(9) },
  recent: { wakeup: hoursAgo(0.01) },
  old1: { run: hoursAgo(2) },
  old2: { wakeup: hoursAgo(3) },
  wrong: { run: hoursAgo(9) },
  badurl: { run: hoursAgo(9) },
  runbusy: { run: hoursAgo(4) },
  pending: { run: hoursAgo(9) },
};
dbState.active = { queued: { run: true }, runbusy: { run: true } };

const parkPath = "park.sock";
const parked = [];
let parkReply = "ready\n";
const parkServer = createServer({ allowHalfOpen: true }, (connection) => {
  let data = "";
  connection.setEncoding("utf8");
  connection.on("data", (chunk) => {
    data += chunk;
    if (!data.endsWith("\n")) return;
    parked.push(data);
    connection.end(
      typeof parkReply === "function" ? parkReply(data.trim()) : parkReply,
    );
  });
});
await new Promise((resolve) => parkServer.listen(parkPath, resolve));
const realUptime = process.uptime;
// The uptime guard is checked against the supplied `now` only through the
// process clock; pin it to two hours so a fresh probe process can test sweeps.
let probeUptime = 7200;
Object.defineProperty(process, "uptime", {
  configurable: true,
  value: () => probeUptime,
});
try {
  process.env.PAPERCLIP_HERMES_CAPACITY_SOCKET = parkPath;
  policy({ enabled: true, pinned_ports: [10001], warm: 4, idle_minutes: 15 });

  // Fresh server: before idle_minutes of uptime, no DB read and no park.
  resetState();
  const freshState = workerParkingState();
  probeUptime = 300;
  const freshSelects = dbState.selects;
  await sweepHermesWorkerParking(db, now);
  await settle(freshState);
  assert.equal(dbState.selects, freshSelects);
  assert.deepEqual(parked, []);
  probeUptime = 7200;

  localState = workerParkingState();
  localState.active[10002] = 1;
  localState.lastSeen[10002] = now;
  __probe.logs.length = 0;
  await sweepHermesWorkerParking(db, now);
  await settle(localState);
  assert.deepEqual(parked.sort(), ["park 10005\n", "park 10006\n"]);
  assert.equal(localState.active[10002], 1);
  assert.equal(localState.parked[10006], true);
  assert.equal(localState.parked[10005], true);
  assert.equal(localState.parked[10009], undefined);
  assert.equal(localState.lastSeen[10009], now);
  assert.equal(localState.parked[10001], undefined);
  assert.equal(localState.lastSeen[10003], now);
  assert.equal(localState.lastSeen[10010], undefined);
  assert.equal(localState.parked[10010], undefined);
  assert.equal(localState.parked[10007], undefined);
  assert.equal(localState.parking[10006], undefined);

  // A parked port is not requested again; warm 0 parks every idle unpinned worker.
  await sweepHermesWorkerParking(db, now);
  await settle(localState);
  assert.deepEqual(parked.sort(), ["park 10005\n", "park 10006\n"]);
  policy({ enabled: true, pinned_ports: [10001], warm: 0, idle_minutes: 15 });
  await sweepHermesWorkerParking(db, now);
  await settle(localState);
  assert.deepEqual(parked.sort(), ["park 10005\n", "park 10006\n"]);

  // Failed park leaves no parked mark and retries on a later sweep.
  resetState();
  const retryState = workerParkingState();
  retryState.active[10002] = 1;
  policy({ enabled: true, pinned_ports: [10001], warm: 0, idle_minutes: 15 });
  parked.length = 0;
  const parkReplies = new Map([
    ["park 10005", "ready\n"],
    ["park 10006", "unavailable\n"],
  ]);
  const originalHandlerReply = parkReply;
  parkReply = (command) => parkReplies.get(command) ?? originalHandlerReply;
  __probe.logs.length = 0;
  await sweepHermesWorkerParking(db, now);
  await settle(retryState);
  assert.deepEqual(parked.sort(), ["park 10005\n", "park 10006\n"]);
  assert.equal(retryState.parked[10005], true);
  assert.equal(retryState.idleSince[10005], undefined);
  assert.equal(retryState.parked[10006], undefined);
  assert.equal(retryState.idleSince[10006], now - 3 * 3_600_000);
  assert.equal(retryState.parking[10005], undefined);
  assert.equal(retryState.parking[10006], undefined);
  assert.equal(retryState.parked[10009], undefined);
  assert.equal(__probe.logs.length, 1);
  parkReply = "ready\n";
  parked.length = 0;
  await sweepHermesWorkerParking(db, now);
  await settle(retryState);
  assert.deepEqual(parked, ["park 10006\n"]);
  assert.equal(retryState.parked[10005], true);
  assert.equal(retryState.parked[10006], true);
  assert.equal(retryState.idleSince[10006], undefined);

  // A waiting wakeup request without a run doesn't keep an idle worker warm. An
  // unfinished run or a recent request does. Dispatch wakes the parked worker.
  const mainRows = dbState.rows;
  const mainActivity = dbState.activity;
  const mainActive = dbState.active;
  try {
    resetState();
    const waitingState = workerParkingState();
    policy({ enabled: true, pinned_ports: [], warm: 0, idle_minutes: 15 });
    dbState.rows = [
      worker("waiting", 10050),
      worker("waitingnew", 10051),
      worker("waitingrun", 10052),
    ];
    dbState.activity = {
      waiting: { run: hoursAgo(9), wakeup: hoursAgo(8) },
      waitingnew: { run: hoursAgo(9), wakeup: hoursAgo(0.1) },
      waitingrun: { run: hoursAgo(9), wakeup: hoursAgo(8) },
    };
    dbState.active = {
      waiting: { wakeup: true },
      waitingnew: { wakeup: true },
      waitingrun: { wakeup: true, run: true },
    };
    parked.length = 0;
    await sweepHermesWorkerParking(db, now);
    await settle(waitingState);
    assert.deepEqual(parked, ["park 10050\n"]);
    assert.equal(waitingState.parked[10050], true);

    await sweepHermesWorkerParking(db, now + 900_000);
    await settle(waitingState);
    assert.deepEqual(parked, ["park 10050\n", "park 10051\n"]);

    assert.equal(await beginHermesWorkerDispatch(10050), true);
    assert.equal(parked.at(-1), "ensure 10050\n");
    assert.equal(waitingState.parked[10050], undefined);
    endHermesWorkerDispatch(10050);
  } finally {
    dbState.rows = mainRows;
    dbState.activity = mainActivity;
    dbState.active = mainActive;
  }

  // A DB read failure is logged and does not throw; disabled policy reads nothing.
  resetState();
  dbState.readAgentsError = true;
  __probe.logs.length = 0;
  await sweepHermesWorkerParking(db, now);
  assert.equal(__probe.logs.length, 1);
  dbState.readAgentsError = false;
  policy({ enabled: false, pinned_ports: [] });
  const selects = dbState.selects;
  await sweepHermesWorkerParking(db, now);
  assert.equal(dbState.selects, selects);

  // An already-parked never-run worker must not reset idleSince or steal a warm slot.
  const savedRows = dbState.rows;
  const savedActivity = dbState.activity;
  const savedActive = dbState.active;
  try {
    resetState();
    const parkedWarmState = workerParkingState();
    policy({ enabled: true, pinned_ports: [], warm: 1, idle_minutes: 15 });
    dbState.rows = [worker("neverrun", 10020), worker("warmworker", 10021)];
    dbState.activity = { warmworker: { run: new Date(now).toISOString() } };
    dbState.active = {};
    parked.length = 0;
    parkReply = "ready\n";

    await sweepHermesWorkerParking(db, now);
    await settle(parkedWarmState);
    assert.deepEqual(parked, []);
    assert.equal(parkedWarmState.idleSince[10020], now);

    dbState.activity.warmworker = { run: new Date(now + 300_000).toISOString() };
    await sweepHermesWorkerParking(db, now + 960_000);
    await settle(parkedWarmState);
    assert.deepEqual(parked, ["park 10020\n"]);
    assert.equal(parkedWarmState.parked[10020], true);
    assert.equal(parkedWarmState.idleSince[10020], undefined);

    await sweepHermesWorkerParking(db, now + 1_500_000);
    await settle(parkedWarmState);
    assert.deepEqual(parked, ["park 10020\n"]);
    assert.equal(parkedWarmState.parked[10020], true);
    assert.equal(parkedWarmState.idleSince[10020], undefined);
    assert.equal(parkedWarmState.lastSeen[10020], undefined);
    assert.equal(parkedWarmState.parked[10021], undefined);

    // Paused workers park when idle and never take a warm place from a ready one.
    resetState();
    const pausedState = workerParkingState();
    policy({ enabled: true, pinned_ports: [10034], warm: 1, idle_minutes: 15 });
    const paused = (id, port, resumeState) =>
      worker(
        id,
        port,
        {},
        {
          lifecycleState: "paused",
          lifecycleOperation: resumeState && { resumeState },
        },
      );
    dbState.rows = [
      worker("ready", 10030),
      paused("paused", 10031, "ready"),
      paused("pausedlegacy", 10032),
      paused("pausedrecent", 10033, "ready"),
      paused("pausedpinned", 10034, "ready"),
      paused("pausedbusy", 10035, "ready"),
      paused("pausedpreparing", 10036, "preparing"),
      paused("pausedverifying", 10037, "verifying"),
      ...["pausing", "resuming", "terminating", "cleaning_up"].map(
        (lifecycleState, index) =>
          worker(lifecycleState, 10040 + index, {}, { lifecycleState }),
      ),
    ];
    dbState.activity = Object.fromEntries(
      dbState.rows.map(({ id }) => [id, { run: hoursAgo(2) }]),
    );
    dbState.activity.ready = { run: hoursAgo(9) };
    dbState.activity.pausedrecent = { run: hoursAgo(0.01) };
    dbState.active = { pausedbusy: { run: true } };
    parked.length = 0;
    await sweepHermesWorkerParking(db, now);
    await settle(pausedState);
    assert.deepEqual(parked.sort(), ["park 10031\n", "park 10032\n"]);

    // Resuming leaves the worker parked; the next turn starts it.
    dbState.rows[1] = worker("paused", 10031);
    await sweepHermesWorkerParking(db, now);
    await settle(pausedState);
    assert.equal(parked.length, 2);
    process.env.PAPERCLIP_HERMES_CAPACITY_SOCKET = parkPath;
    policy({ enabled: true, pinned_ports: [], warm: 1, idle_minutes: 15 });
    assert.equal(await beginHermesWorkerDispatch(10031), true);
    assert.equal(parked.at(-1), "ensure 10031\n");
    assert.equal(pausedState.parked[10031], undefined);
    endHermesWorkerDispatch(10031);
  } finally {
    dbState.rows = savedRows;
    dbState.activity = savedActivity;
    dbState.active = savedActive;
  }
} finally {
  Object.defineProperty(process, "uptime", { configurable: true, value: realUptime });
  await new Promise((resolve) => parkServer.close(resolve));
}

// /health wait: retries a starting worker, sends the Authorization header,
// logs the wait once, and rejects a bad key instead of polling.
{
  let status = 503;
  let seenAuth = null;
  const healthServer = createHttpServer((request, response) => {
    if (request.url === "/api/health") {
      seenAuth = request.headers.authorization ?? null;
      response.writeHead(status, { "content-type": "application/json" });
      response.end("{}");
      return;
    }
    response.writeHead(404);
    response.end();
  });
  await new Promise((resolve) => healthServer.listen(0, "127.0.0.1", resolve));
  // A base URL with a path and trailing slash must keep the path, matching
  // apiUrl(baseUrl, "/health") in execute.ts.
  const base = `http://127.0.0.1:${healthServer.address().port}/api/`;
  try {
    const logs = [];
    setTimeout(() => {
      status = 200;
    }, 50);
    await waitForHermesWorkerHealth(base, "test-key", (line) => logs.push(line));
    assert.equal(seenAuth, "Bearer test-key");
    assert.equal(logs.length, 1);
    assert.match(
      logs[0],
      /waiting for worker \/health at http:\/\/127\.0\.0\.1:\d+\/api\/health/,
    );
    status = 401;
    const started = Date.now();
    await assert.rejects(
      waitForHermesWorkerHealth(base, "bad-key"),
      /rejected the API key \(HTTP 401\)/,
    );
    assert.ok(Date.now() - started < 2_000, "401 must not poll until the deadline");
  } finally {
    await new Promise((resolve) => healthServer.close(resolve));
  }
}

// execute() must fall through to executeRun on HTTP 401/403 from /health
// instead of wrapping auth failures as transient_upstream worker unavailability,
// and must delegate disallowed remote plain-HTTP or non-HTTP endpoints straight
// to executeRun without contacting the capacity socket or /health.
{
  const executeFnMatch = executeSource.match(
    /export async function execute\([\s\S]*\n}/,
  );
  assert(executeFnMatch, "execute not found in patched execute.ts");
  const isLoopback = (hostname) => {
    const value = hostname.toLowerCase().replace(/^\[|\]$/g, "");
    return (
      value === "localhost" ||
      value === "::1" ||
      value === "0:0:0:0:0:0:0:1" ||
      value === "127.0.0.1" ||
      /^127(?:\.\d{1,3}){3}$/.test(value)
    );
  };
  const normalizeBaseUrl = (value) => {
    try {
      const url = new URL(value);
      if (url.protocol !== "http:" && url.protocol !== "https:") return null;
      url.pathname = url.pathname.replace(/\/+$/, "");
      url.search = "";
      url.hash = "";
      return url;
    } catch {
      return null;
    }
  };
  const isRemotePlainHttp = (url) =>
    url.protocol === "http:" && !isLoopback(url.hostname);
  const allowsInsecureRemoteHttp = (config) => {
    const value = config.dangerouslyAllowInsecureRemoteHttp;
    if (typeof value === "boolean") return value;
    if (typeof value === "string") {
      return ["1", "true", "yes", "on"].includes(value.trim().toLowerCase());
    }
    return false;
  };
  const makeExecute = (deps) =>
    new Function(
      "workerParkingPort",
      "normalizeBaseUrl",
      "isRemotePlainHttp",
      "allowsInsecureRemoteHttp",
      "beginHermesWorkerDispatch",
      "endHermesWorkerDispatch",
      "waitForHermesWorkerHealth",
      "executeRun",
      `${stripTypeScriptTypes(executeFnMatch[0].replace(/^export /, ""))}\nreturn execute;`,
    )(
      deps.workerParkingPort ?? workerParkingPort,
      normalizeBaseUrl,
      isRemotePlainHttp,
      allowsInsecureRemoteHttp,
      deps.begin,
      deps.end,
      deps.wait,
      deps.run,
    );

  for (const authStatus of [401, 403]) {
    let executedRun = 0;
    let ended = 0;
    const executeFn = makeExecute({
      workerParkingPort: () => 18642,
      begin: async () => true,
      end: () => {
        ended += 1;
      },
      wait: async () => {
        throw new Error(
          `Hermes worker /health rejected the API key (HTTP ${authStatus})`,
        );
      },
      run: async () => {
        executedRun += 1;
        return { exitCode: 1, errorFamily: "auth", errorCode: `http_${authStatus}` };
      },
    });
    const result = await executeFn({
      config: {
        managedProfile: true,
        apiBaseUrl: "http://127.0.0.1:18642",
        apiKey: "bad-key",
      },
      onLog: () => {},
    });
    assert.equal(executedRun, 1, `HTTP ${authStatus} must fall through to executeRun`);
    assert.equal(ended, 1, `HTTP ${authStatus} must release the dispatch hold once`);
    assert.equal(result.errorFamily, "auth");
    assert.equal(result.errorCode, `http_${authStatus}`);
  }
  let endedOnTransient = 0;
  let ranOnTransient = 0;
  const executeTransient = makeExecute({
    workerParkingPort: () => 18642,
    begin: async () => true,
    end: () => {
      endedOnTransient += 1;
    },
    wait: async () => {
      throw new Error(
        "Hermes worker /health did not answer within 900 s (ECONNREFUSED)",
      );
    },
    run: async () => {
      ranOnTransient += 1;
      return { exitCode: 0 };
    },
  });
  const transient = await executeTransient({
    config: {
      managedProfile: true,
      apiBaseUrl: "http://127.0.0.1:18642",
      apiKey: "ok-key",
    },
    onLog: () => {},
  });
  assert.equal(ranOnTransient, 0);
  assert.equal(endedOnTransient, 1);
  assert.equal(transient.errorFamily, "transient_upstream");
  assert.equal(transient.errorCode, "hermes_gateway_worker_unavailable");

  // Remote plain HTTP without escape hatch delegates straight to executeRun.
  let deniedBegin = 0;
  let deniedWait = 0;
  let deniedEnd = 0;
  let deniedRun = 0;
  const executeDenied = makeExecute({
    begin: async () => {
      deniedBegin += 1;
      return true;
    },
    wait: async () => {
      deniedWait += 1;
    },
    end: () => {
      deniedEnd += 1;
    },
    run: async () => {
      deniedRun += 1;
      return { exitCode: 1, errorCode: "hermes_gateway_plain_http_remote_denied" };
    },
  });
  const denied = await executeDenied({
    config: {
      managedProfile: true,
      apiBaseUrl: "http://hermes.example.com:18642",
      apiKey: "secret-key",
    },
    onLog: () => {},
  });
  assert.equal(deniedBegin, 0);
  assert.equal(deniedWait, 0);
  assert.equal(deniedEnd, 0);
  assert.equal(deniedRun, 1);
  assert.equal(denied.errorCode, "hermes_gateway_plain_http_remote_denied");

  // Same remote plain-HTTP URL with explicit escape hatch uses ensure + /health.
  let escapedBegin = 0;
  let escapedWait = 0;
  let escapedEnd = 0;
  let escapedRun = 0;
  const executeEscaped = makeExecute({
    begin: async () => {
      escapedBegin += 1;
      return true;
    },
    wait: async () => {
      escapedWait += 1;
    },
    end: () => {
      escapedEnd += 1;
    },
    run: async () => {
      escapedRun += 1;
      return { exitCode: 0 };
    },
  });
  const escaped = await executeEscaped({
    config: {
      managedProfile: true,
      apiBaseUrl: "http://hermes.example.com:18642",
      apiKey: "secret-key",
      dangerouslyAllowInsecureRemoteHttp: true,
    },
    onLog: () => {},
  });
  assert.equal(escapedBegin, 1);
  assert.equal(escapedWait, 1);
  assert.equal(escapedEnd, 1);
  assert.equal(escapedRun, 1);
  assert.equal(escaped.exitCode, 0);

  // Non-HTTP URL delegates straight to executeRun without ensure or /health.
  let ftpBegin = 0;
  let ftpWait = 0;
  let ftpEnd = 0;
  let ftpRun = 0;
  const executeFtp = makeExecute({
    begin: async () => {
      ftpBegin += 1;
      return true;
    },
    wait: async () => {
      ftpWait += 1;
    },
    end: () => {
      ftpEnd += 1;
    },
    run: async () => {
      ftpRun += 1;
      return { exitCode: 1, errorCode: "hermes_gateway_api_base_url_invalid" };
    },
  });
  const ftp = await executeFtp({
    config: {
      managedProfile: true,
      apiBaseUrl: "ftp://127.0.0.1:18642",
      apiKey: "secret-key",
    },
    onLog: () => {},
  });
  assert.equal(ftpBegin, 0);
  assert.equal(ftpWait, 0);
  assert.equal(ftpEnd, 0);
  assert.equal(ftpRun, 1);
  assert.equal(ftp.errorCode, "hermes_gateway_api_base_url_invalid");
}

console.log("worker parking runtime probes passed");
