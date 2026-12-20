"""Conftest de apps/planner/tests: pone el root del repo en sys.path para poder
importar `apps.planner.*` cuando pytest corre desde la raíz del repo.
Safary16
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]  # tests -> planner -> apps -> repo root
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))