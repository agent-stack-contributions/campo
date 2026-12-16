# MLflow experiment tracking component

Encapsulates MLflow experiment tracking deployment templates and Docker build files for
Campo.

- [`deploy/files/mlflow.Dockerfile`](deploy/files/mlflow.Dockerfile): adds basic
  authentication dependencies (`Flask-WTF` and `WTForms`) onto the pinned MLflow base
  image.
- [`deploy/templates/mlflow.compose.yml.j2`](deploy/templates/mlflow.compose.yml.j2):
  Compose template for the MLflow tracking server.
