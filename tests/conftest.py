"""Load the integration's pure modules without Home Assistant.

The package ``__init__`` imports Home Assistant, which the host test run does
not install. A bare package object whose ``__path__`` points at the
integration directory lets ``btlegrand_x8000.polling`` and
``btlegrand_x8000.const`` import normally (their relative imports resolve
inside it) while the package ``__init__`` never runs.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

PACKAGE = "btlegrand_x8000"
PACKAGE_DIR = Path(__file__).resolve().parent.parent / "custom_components" / PACKAGE

if PACKAGE not in sys.modules:
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(PACKAGE_DIR)]
    sys.modules[PACKAGE] = package
