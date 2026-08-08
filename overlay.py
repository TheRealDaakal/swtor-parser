"""Compatibility facade for the overlay implementations.

Concrete overlay classes live in the ``overlays`` package. The historical
``overlay`` module remains import-compatible for existing callers.
"""

from overlays.bar_overlay import BarOverlay
from overlays.hot_overlay import HotOverlay
from overlays.hot_grid_overlay import HotGridOverlay
from overlays.timer_overlay import TimerOverlay
from overlays.alert_overlay import AlertOverlay
from overlays.boss_health_overlay import BossHealthOverlay
from overlays.notes_overlay import NotesOverlay
