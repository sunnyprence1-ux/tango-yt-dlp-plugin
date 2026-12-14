"""Uppcoder entrypoint for the Tango Recorder dashboard."""
import os

# Uppcoder's Python app template uses port 8000 when no platform PORT exists.
os.environ.setdefault("PORT", "8000")

from web.recorder import main


if __name__ == "__main__":
    main()
