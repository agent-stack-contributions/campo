"""Keep the command used by installed feedback services."""

from control_plane.host.feedback.bridge import main

if __name__ == "__main__":
    raise SystemExit(main())
