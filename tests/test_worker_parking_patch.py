from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH = IMAGE / "paperclip-worker-parking.patch"


def test_worker_parking_patch_is_in_managed_and_reporting_series():
    entries = [
        line.split()
        for line in (IMAGE / "series").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    variants = next(variants for patch, *variants in entries if patch == PATCH.name)
    assert variants == ["managed", "reporting-line"]
    assert entries[-1][0] == PATCH.name


def test_worker_parking_patch_has_ensure_disabled_gate_and_idle_sweep():
    text = PATCH.read_text()
    assert "ensure ${port}" in text
    assert "park ${worker.port}" in text
    assert "hermes-parking.json" in text
    assert 'errorFamily: "transient_upstream"' in text
    assert "PAYLOAD" not in text
    # Review 533: parking runs in its own guarded promise, outside the
    # lifecycle sweep promise, so a slow park cannot delay lifecycle work.
    assert "let parking: Promise<void> | undefined;" in text
    assert "function startParking()" in text
    # Reviews 540/541: park stops two services sequentially at 120 s each,
    # so the PARK_TIMEOUT_MS rationale must state 240 s, not a 120 s worst
    # case, and must name the renamed parkingAvailable() helper.
    assert "240 s worst" in text
    assert "parkingAvailable()" in text
    assert "parkingEnabled()" not in text
    assert "120 s worst case" not in text


def test_worker_parking_patch_does_not_touch_deploy_or_compose():
    text = PATCH.read_text()
    touched = [
        line.split(" b/", 1)[1]
        for line in text.splitlines()
        if line.startswith("diff --git ")
    ]
    assert touched == [
        "packages/adapters/hermes/src/gateway/server/execute.ts",
        "packages/adapters/hermes/src/gateway/server/worker-parking.ts",
        "server/src/modules/agent-lifecycle/index.ts",
        "server/src/services/hermes-capacity.ts",
        "server/src/services/hermes-gateway-lifecycle.ts",
        "server/src/services/hermes-worker-parking.ts",
    ]
    assert all(
        not path.startswith("deploy/") and "compose" not in path for path in touched
    )
