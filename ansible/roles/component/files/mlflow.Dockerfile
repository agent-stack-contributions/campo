FROM ghcr.io/mlflow/mlflow@sha256:2cc40b3208991940d824d04f339833a0b69507569012aa5ec545690608602fc0
RUN python -m pip install --no-cache-dir --no-deps Flask-WTF==1.3.0 WTForms==3.3.2
