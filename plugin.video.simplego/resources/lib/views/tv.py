"""Kodi TV: the settings' buttons that help set up IPTV Simple and refresh the files it reads."""

import xbmcgui

from resources.lib import kodiutil

_s = kodiutil.string


class TvViews:
    """Kodi TV's actions (see views.routes).

    :param call: the plugin call (see views.call.Call)
    """

    def __init__(self, call):
        self._call = call

    def do_tv_setup(self):
        """Tell what to set in IPTV Simple, then open its add-on configurations (the settings' button).

        The add-on installs, enables and configures nothing of IPTV Simple's: another add-on's files
        are the user's to change (https://kodi.wiki/view/Add-on_rules#Requirements_for_all_python_addons).
        """
        from resources.lib.tv import fileserver
        from resources.lib.tv import kodipvr
        from resources.lib.tv import tvfiles

        dialog = xbmcgui.Dialog()
        if not kodipvr.is_iptv_simple_on():
            dialog.ok(_s(30224), _s(30031))
            return
        port = fileserver.setting_port()
        addresses = (fileserver.address(port, tvfiles.PLAYLIST), fileserver.address(port, tvfiles.GENRE_MAP))
        # Kodi's text viewer: the steps would need scrolling in an OK dialog.
        dialog.textviewer(_s(30224), _s(30208) % addresses)
        # Closed first: the settings dialog saves what it shows when it closes; opened again at the
        # end, as it was.
        kodiutil.close_settings()
        kodipvr.open_iptv_simple_settings()
        kodiutil.open_settings()

    def do_tv_refresh(self):
        """Refresh the Kodi TV files now, as the schedule does (the settings' button).

        Fetches only stale blocks, so it is mostly done in a second (see exportprogress.LateProgressDialog).
        """
        from resources.lib.tv import exportprogress
        from resources.lib.tv import iptvfiles
        from resources.lib.tv import kodipvr

        # The settings dialog stays open: closing and opening it again flashes the whole window.
        progress = exportprogress.LateProgressDialog(_s(30213))
        result = None
        try:
            result = kodipvr.export(self._call.client, progress=progress)
        except iptvfiles.Cancelled:
            pass
        finally:
            progress.close(result)  # its notification says what was exported
