#!/usr/bin/env python3
"""Compatibility alias for the legacy baseline diagnostic runner.

The previous optimized file duplicated the implementation and could silently
diverge. Canonical research uses ``scripts/run_matched_baselines.py``.
"""

from __future__ import annotations

from run_baselines import main


if __name__ == "__main__":
    main()
