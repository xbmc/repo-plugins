# Copyright 2026 Mohamed El Morabity
"""Messages in the Kodi log."""

from __future__ import annotations

import xbmc


def debug(message: str) -> None:
    """Write a debug message, preceded by the identifier of the add-on."""
    xbmc.log(f"[plugin.video.francetv] {message}", xbmc.LOGDEBUG)
