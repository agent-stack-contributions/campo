# mypy: ignore-errors
"""Train a small deterministic model and record it in MLflow.

MLflow and the frozen environment only exist inside the sandbox image, so this
script is neither imported nor executed by the test suite itself.

The data scientist runs this through the shared queue, so it writes only where
it is told and takes the tracking credentials from the job environment.
"""

import json
import platform
import sys
import time
from pathlib import Path

import mlflow

EXPERIMENT = "data-science-qualification"
TAG = "campo.qualification"
EXACT = 1e-6


def load() -> list[dict[str, float]]:
    """The shared dataset, copied into the project by the data scientist."""
    return json.loads(Path("dataset.json").read_text(encoding="utf-8"))["rows"]


def fit(rows: list[dict[str, float]]) -> tuple[float, float]:
    """Least squares fit for one feature, in plain Python."""
    xs = [row["x"] for row in rows]
    ys = [row["y"] for row in rows]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    spread = sum((x - mean_x) ** 2 for x in xs)
    slope = (
        sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / spread
    )
    return slope, mean_y - slope * mean_x


def score(rows: list[dict[str, float]], model: tuple[float, float]) -> float:
    """The share of rows the model reproduces exactly."""
    slope, intercept = model
    good = sum(
        1 for row in rows if abs(slope * row["x"] + intercept - row["y"]) <= EXACT
    )
    return good / len(rows)


def main() -> None:
    out = Path(sys.argv[1])
    started = time.monotonic()
    rows = load()
    model = fit(rows)
    (out / "model.json").write_text(
        json.dumps({"slope": model[0], "intercept": model[1]}), encoding="utf-8"
    )
    mlflow.set_experiment(EXPERIMENT)
    with mlflow.start_run() as run:
        mlflow.set_tag(TAG, str(run.info.run_id))
        mlflow.log_param("rows", len(rows))
        mlflow.log_metric("accuracy", score(rows, model))
        mlflow.log_metric("intercept", model[1])
        mlflow.log_artifact(str(out / "model.json"))
        record = {
            "run_id": run.info.run_id,
            "experiment_id": run.info.experiment_id,
            "artifact_uri": run.info.artifact_uri,
            "python_version": platform.python_version(),
            "wall_seconds": round(time.monotonic() - started, 3),
        }
    (out / "run.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
