#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wake-observer — checkout launcher for the hermes_wake.observer package module."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hermes_wake.observer import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
