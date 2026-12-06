# SPDX-License-Identifier: Apache-2.0
"""Allow running `python -m taskinity`."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
