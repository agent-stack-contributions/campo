import { spawn } from "node:child_process";
import { isAbsolute } from "node:path";
import { fileURLToPath } from "node:url";

const recipe = fileURLToPath(new URL("./reconcile.py", import.meta.url));

// Install this callback as a required lifecycle effect in a trusted worker.
// Neither the executable nor the policy path comes from a lifecycle payload.
export function createOnAgentLifecycle({ python, policy, timeout = 25_000 }) {
  if (![python, policy].every((path) => typeof path === "string" && isAbsolute(path))) {
    throw new Error(
      "The lifecycle requires absolute trusted executable and policy paths",
    );
  }
  return async function onAgentLifecycle({
    companyId,
    agentId,
    operationId,
    version,
    phase,
    binding,
  }) {
    const pending = { operationId, version, status: "pending" };
    return new Promise((resolve) => {
      const child = spawn(python, [recipe, "--policy", policy], {
        env: { PATH: "/usr/bin:/bin" },
        stdio: ["pipe", "pipe", "ignore"],
        timeout,
      });
      let output = "";
      child.stdout.setEncoding("utf8");
      child.stdout.on("data", (chunk) => {
        if (output.length + chunk.length > 4096) {
          child.kill();
        } else {
          output += chunk;
        }
      });
      child.on("error", () => resolve(pending));
      child.stdin.on("error", () => resolve(pending));
      child.on("close", (code) => {
        if (code !== 0) return resolve(pending);
        try {
          const result = JSON.parse(output);
          if (
            result.operationId === operationId &&
            result.version === version &&
            result.status === "complete"
          ) {
            return resolve({ ...pending, status: "complete" });
          }
        } catch {
          // A broken or interrupted helper must not release the lifecycle gate.
        }
        resolve(pending);
      });
      child.stdin.end(
        JSON.stringify({ companyId, agentId, operationId, version, phase, binding }),
      );
    });
  };
}
