"""Run the Campo local GPU power and hardware-wear cost meter."""

from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path

from control_plane.local_meter.pricing import MeterConfig
from control_plane.local_meter.proxy import LocalMeterServer


def main(argv: list[str] | None = None) -> int:
    """Start the local model cost meter proxy from a YAML configuration file."""
    parser = argparse.ArgumentParser(
        description="Meter local GPU electricity and hardware wear on OpenAI-compatible responses."
    )
    parser.add_argument(
        "--config",
        required=True,
        type=Path,
        help="Path to the YAML configuration file.",
    )
    args = parser.parse_args(argv)
    config = MeterConfig.from_yaml(args.config)
    server = LocalMeterServer(config)

    def _stop(*_: object) -> None:
        server.shutdown()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    host, port = config.listen
    print(
        f"Campo local meter listening on http://{host}:{port} -> {config.upstream_url}",
        flush=True,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
