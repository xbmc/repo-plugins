"""Kodi TV: the settings' buttons that put the channels and the guide into Kodi's TV menu or take them out."""

import xbmcgui

from resources.lib import kodiutil

_s = kodiutil.string
_log = kodiutil.log


class TvViews:
    """Kodi TV's actions (see views.routes).

    :param call: the plugin call (see views.call.Call)
    """

    def __init__(self, call):
        self._call = call

    def do_tv_toggle(self):
        """Switch the TV menu on or off (the settings' row, its state on the right; see kodipvr.show_state)."""
        from resources.lib.tv import kodipvr

        return self.do_tv_off() if kodipvr.enabled() else self.do_tv_on()

    def do_tv_on(self):
        """Show the channels and the guide in Kodi's TV menu (the settings' button).

        Kodi's own question to install or enable IPTV Simple comes first, then ours for what Kodi has
        no dialog for (our source in IPTV Simple's settings, the guide's download). Last, IPTV Simple's
        own add-on configurations open, where the user enables the source and Kodi starts it.
        """
        from resources.lib.tv import exportprogress
        from resources.lib.tv import iptvfiles
        from resources.lib.tv import kodipvr

        dialog = xbmcgui.Dialog()
        kodipvr.ensure_iptv_simple()
        if not kodipvr.is_iptv_simple_on():
            dialog.ok(kodiutil.name(), _s(30031))
            return
        # Writing into another add-on's settings needs the user's clear yes:
        # https://kodi.wiki/view/Add-on_rules#Requirements_for_all_python_addons
        if not dialog.yesno(_s(30206), _s(30208)):
            return
        # The settings dialog saves what it shows when it closes: closed first,
        # so it does not put the switch back; opened again at the end, so it
        # lists the TV guide category.
        kodiutil.close_settings()
        was_running = kodipvr.is_our_source_running()
        progress = xbmcgui.DialogProgress()
        progress.create(_s(30224), _s(30032))
        try:
            counts = kodipvr.add_our_source(self._call.client, exportprogress.ProgressDialog(progress))
        except iptvfiles.Cancelled:
            counts = None
        finally:
            progress.close()
        if counts:
            if not was_running:
                kodipvr.open_iptv_simple_settings()
            if kodipvr.is_our_source_running():
                kodipvr.show_state(True)
                _log("TV menu switched on (%d channels, %d programmes)" % counts)
                if was_running:
                    # Nothing was started, so IPTV Simple reads the new files at its next refresh.
                    dialog.ok(kodiutil.name(), _s(30144) % counts)
            else:
                kodipvr.remove_our_source()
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

    def do_tv_off(self):
        """Take the channels and the guide out of Kodi's TV menu (the settings' button).

        After our question, IPTV Simple's own add-on configurations open, where the user removes our
        source (or disables it) and Kodi stops it. A disabled IPTV Simple runs nothing to stop.
        """
        from resources.lib.tv import kodipvr

        if not xbmcgui.Dialog().yesno(_s(30207), _s(30209)):
            return
        kodiutil.close_settings()
        if kodipvr.is_iptv_simple_on():
            kodipvr.open_iptv_simple_settings()
        if not kodipvr.is_our_source_running():
            kodipvr.remove_our_source()
            _log("TV menu switched off")
        kodiutil.open_settings()
