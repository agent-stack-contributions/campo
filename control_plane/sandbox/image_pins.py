"""Declarative image-recipe and pin-input tables for sandbox image caching."""

from control_plane.sandbox.release import PACKAGE_DIR

GATEWAY_DEFAULTS_INPUT = "components/agent-runtime/hermes/deploy/hermes-gateway.json"
PAPERCLIP_CLI_INPUT = f"{PACKAGE_DIR}/paperclip_cli.py"
PATCH_SERIES = (
    "components/agent-runtime/hermes/image/series",
    "components/orchestration/paperclip/image/series",
)
IMAGE_RECIPES = {
    "paperclip-reporting-line": (
        PATCH_SERIES[1],
        "paperclip-managed.Dockerfile",
        "reporting-line",
    ),
    "hermes-standing": (PATCH_SERIES[0], "hermes.Dockerfile", "baseline"),
    "hermes-managed": (PATCH_SERIES[0], "hermes.Dockerfile", "managed"),
}
# pins.env keys consumed by build.sh and Dockerfiles per family (+ SOURCE_DATE_EPOCH).
IMAGE_BUILD_PINS = {
    "paperclip": (
        "PAPERCLIP_BASE_IMAGE",
        "PAPERCLIP_SOURCE",
        "PAPERCLIP_BASE_REVISION",
    ),
    "hermes": (
        "HERMES_BASE_IMAGE",
        "HERMES_SOURCE",
        "HERMES_BASE_REVISION",
        "HERMES_ADAPTER_SOURCE",
        "HERMES_ADAPTER_REVISION",
        "HERMES_OTEL_SOURCE",
        "HERMES_OTEL_REVISION",
        "HERMES_OTEL_TAG",
        "CLAUDE_CODE_URL",
        "CLAUDE_CODE_SHA256",
        "CLAUDE_PLUGIN_ARCHIVE",
        "CLAUDE_PLUGIN_SHA256",
        "CLAUDE_PLUGIN_REVISION",
        "PUEUE_VERSION",
        "PUEUE_URL",
        "PUEUE_SHA256",
        "PUEUED_URL",
        "PUEUED_SHA256",
        "UV_VERSION",
        "UV_URL",
        "UV_SHA256",
    ),
}
INPUTS = (
    "config/catalog/components.yml",
    "qualification/ci/ubuntu-24.04.yaml",
    "requirements.lock",
    "requirements.yml",
    "components/orchestration/paperclip/reporting/compose.yml",
    "components/orchestration/paperclip/cli/package.json",
    "components/orchestration/paperclip/cli/pnpm-lock.yaml",
    "components/orchestration/paperclip/cli/pnpm-workspace.yaml",
    PAPERCLIP_CLI_INPUT,
    "components/build/build.sh",
    "components/build/pins.env",
    "components/orchestration/paperclip/image/paperclip-managed.Dockerfile",
    "components/agent-runtime/hermes/image/hermes.Dockerfile",
)

# Keep the old bundle keys when the host reads a revision from before the series files.
LEGACY_PATCH_INPUTS = (
    "components/agent-runtime/hermes/image/hermes-readiness.patch",
    "components/agent-runtime/hermes/image/hermes-served-runtime.patch",
    "components/agent-runtime/hermes/image/hermes-cache-tokens.patch",
    "components/agent-runtime/hermes/image/hermes-run-cost.patch",
    "components/agent-runtime/hermes/image/hermes-managed-profile.patch",
    "components/orchestration/paperclip/image/paperclip-readiness.patch",
    "components/orchestration/paperclip/image/paperclip-hermes-cache-reads.patch",
    "components/orchestration/paperclip/image/paperclip-hermes-served-model.patch",
    "components/orchestration/paperclip/image/paperclip-hermes-cache-writes.patch",
    "components/orchestration/paperclip/image/paperclip-managed-profile.patch",
    "components/orchestration/paperclip/image/paperclip-forgejo-access.patch",
    "components/orchestration/paperclip/image/paperclip-unblock-notification.patch",
    "components/orchestration/paperclip/image/paperclip-reporting-line.patch",
    "components/orchestration/paperclip/image/paperclip-workspace-handoff.patch",
)
