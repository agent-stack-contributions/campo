"""Diagnostics a failed sandbox update keeps for the operator."""

from control_plane.sandbox import diagnostics


def test_diagnostics_redact_values_but_keep_names():
    text = (
        "CAMPO_MODEL_API_KEY=abc123\n"
        "  api_key: null\n"
        "  token: hunter2\n"
        "Authorization: Bearer xyz\n"
        "CLAUDE_CODE_OAUTH_TOKEN\n"
        "seen sk-ant-oat01-secretvalue in output\n"
        "gateway_state: stopped\n"
    )
    redacted = diagnostics.redact(text)
    for secret in ("abc123", "hunter2", "xyz", "secretvalue"):
        assert secret not in redacted
    assert "api_key: null" in redacted
    assert "CLAUDE_CODE_OAUTH_TOKEN" in redacted
    assert "gateway_state: stopped" in redacted
    assert diagnostics.redact_mapping({"api_key_file": "/k", "token": "t"}) == {
        "api_key_file": "/k",
        "token": "<redacted>",
    }


def test_diagnostics_name_the_guest_recipe_error(tmp_path):
    # The Compose step hides its result with no_log; Ansible still prints the cause.
    report = (
        "\n===== recipe errors =====\n"
        "TASK [component : Apply native Compose project] ****\n"
        "[ERROR]: Task failed: Module failed: General error: container "
        "campo-sandbox-paperclip-slot-11005-dashboard-1 is unhealthy\n"
        "\n===== disk =====\n"
        "[ERROR]: not from the recipe\n"
    )
    cause = "General error: container campo-sandbox-paperclip-slot-11005-dashboard-1 is unhealthy"
    assert diagnostics.guest_error(report) == cause
    fatal = (
        "===== recipe errors =====\n"
        'fatal: [localhost]: FAILED! => {"changed": false, "msg": "port in use"}\n'
    )
    assert diagnostics.guest_error(fatal) == "port in use"
    assert diagnostics.guest_error("===== recipe errors =====\n") is None

    (tmp_path / "summary.txt").write_text(f"operation: upgrade\nguest error: {cause}\n")
    error = RuntimeError("A guest command returned non-zero exit status 1.")
    assert diagnostics.failure_line(error, tmp_path) == cause
    assert diagnostics.failure_line(error) == str(error)
