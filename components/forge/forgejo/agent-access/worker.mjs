import { definePlugin, runWorker } from "@paperclipai/plugin-sdk";
import { createOnAgentLifecycle } from "./lifecycle.mjs";

const reconcile = createOnAgentLifecycle({
  python: "/usr/bin/python3",
  policy: "/etc/paperclip/forgejo-agent-access.json",
});
let context;
const plugin = definePlugin({
  async setup(ctx) {
    context = ctx;
  },
  async onAgentLifecycle(event) {
    const { companyId, agentId, operationId, version, phase } = event;
    const complete = { operationId, version, status: "complete" };
    if (phase === "terminating") return reconcile(event);
    if (phase !== "preparing") return complete;

    const agent = await context.agents.get(agentId, companyId);
    if (!agent) return { ...complete, status: "pending" };
    const config = agent.adapterConfig;
    if (agent.adapterType !== "hermes_gateway" || config?.managedProfile !== true)
      return complete;

    return reconcile({
      ...event,
      binding: {
        role: agent.role,
        campoRole: agent.metadata?.campoRole,
        campoIdentity: agent.metadata?.campoIdentity,
        gateway: config.apiBaseUrl,
        dashboard: config.managedProfileAdminOrigin,
        profile: config.expectedProfile,
      },
    });
  },
});

export default plugin;
runWorker(plugin, import.meta.url);
