# -*- coding: utf-8 -*-
"""Kodi service entry point for weather.china.

Keep this file minimal: the refresh loop lives in resources/lib/background.py.
"""
from resources.lib import background

if __name__ == "__main__":
    background.run()
