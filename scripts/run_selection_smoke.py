#!/usr/bin/env python3
"""Deprecated selection-v1 smoke entry point.

Protocol-v1 performed an in-process encoder self-check and built its codebook
from evaluation data. Use the protocol-v2 split, generation, independent decode,
and matched-evaluation commands documented in ``docs/reproducibility.md``.
"""

from __future__ import annotations

import argparse


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    parser.error(
        "selection-v1 smoke testing is disabled; follow the protocol-v2 workflow in "
        "docs/reproducibility.md"
    )


if __name__ == "__main__":
    main()
