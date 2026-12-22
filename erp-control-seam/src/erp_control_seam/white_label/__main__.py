"""Module entrypoint for `python -m erp_control_seam.white_label`."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
