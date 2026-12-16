export default {
  id: "campo.forgejo-agent-access",
  apiVersion: 1,
  version: "0.1.0",
  displayName: "Forgejo agent access",
  description: "Grant and revoke repository access for managed Hermes agents.",
  author: "Campo contributors",
  categories: ["automation"],
  capabilities: ["agents.lifecycle.manage", "agents.read"],
  agentLifecycle: true,
  entrypoints: { worker: "./worker.mjs" },
};
