"""
auto_profile.py

Switches the floating-overlay profile on its own when you zone into a
matching instance -- e.g. an "8-player Master" rule that brings up the raid
layout, a "4-player" rule that brings up a smaller flashpoint one -- instead
of reapplying a profile by hand every time.

Driven entirely by the combat log's own AreaEntered line, which carries the
instance's group size and difficulty ("The Dread Fortress  8 Player Master").
Open-world areas carry neither, so rules only ever describe instances; zoning
into the fleet or the open world leaves whatever layout is up alone.

The log reader thread feeds events in; the Tk thread (OverlayManager's
refresh tick) takes the pending profile name and applies it, because
rebuilding Toplevels has to happen there -- same split every other cross-
thread overlay action uses.
"""
import threading
from typing import List, Optional

import storage


def match_rule(rules: List[dict], group_size: Optional[int], difficulty: Optional[str]) -> Optional[str]:
    """Profile name of the FIRST rule that fits, or None. A rule field left
    as None matches anything, so order the specific rules before broad ones."""
    for rule in rules:
        if rule["group_size"] is not None and rule["group_size"] != group_size:
            continue
        if rule["difficulty"] is not None and rule["difficulty"] != difficulty:
            continue
        return rule["profile"]
    return None


class AreaProfileSwitcher:
    def __init__(self):
        self._lock = threading.Lock()
        self._pending: Optional[str] = None
        self._last_area: Optional[str] = None

    def feed(self, event) -> None:
        if not event.is_area_entered:
            return
        # SWTOR can repeat AreaEntered for the area you're already in;
        # reapplying then would throw away any frame you'd just moved.
        if event.effect_name == self._last_area:
            return
        self._last_area = event.effect_name
        if event.group_size is None:
            return  # open world / fleet: rules only describe instances
        name = match_rule(storage.load_auto_profile_rules(), event.group_size, event.difficulty)
        if name:
            with self._lock:
                self._pending = name

    def take(self) -> Optional[str]:
        """The profile to apply now, once -- None if nothing is waiting."""
        with self._lock:
            name, self._pending = self._pending, None
            return name
