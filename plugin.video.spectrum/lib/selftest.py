"""Settings > Test connection: checks what the add-on needs, here, with this
account, and changes nothing. The report has counts and codes only: no
channel or programme names, addresses or account details."""

import platform

import xbmc
import xbmcaddon

from lib.api import ApiError, NoAnswer


def version_of(addon_id):
    try:
        return xbmcaddon.Addon(addon_id).getAddonInfo("version")
    except RuntimeError:
        return "not installed"


def run(on_step, api):
    """(number of failures, report). on_step(name) returns False to stop."""
    lines = ["plugin.video.spectrum %s" % version_of("plugin.video.spectrum"),
             "Kodi %s, %s %s" % (xbmc.getInfoLabel("System.BuildVersion"), platform.system(), platform.machine()),
             "InputStream Adaptive %s, Helper %s" % (version_of("inputstream.adaptive"),
                                                     version_of("script.module.inputstreamhelper")), ""]
    failed = [0]

    def step(name, check):
        if not on_step(name):
            raise KeyboardInterrupt
        try:
            result, text = check()
        except Exception as exc:  # noqa: BLE001  any failure is the result
            failed[0] += 1
            lines.append("[COLOR red]FAIL[/COLOR]  %s: %s" % (
                name, str(exc) if isinstance(exc, ApiError) else type(exc).__name__))
            return None
        lines.append("[COLOR limegreen]OK[/COLOR]  %s: %s" % (name, text))
        return result

    def account():
        loc = api.location()
        return True, "signed in, %s" % ("at home" if loc.get("behindOwnModem") else "away from home")

    def channels():
        found = api.playable_channels()
        if not found:
            raise ApiError("none included")
        return found, "%d to watch" % len(found)

    def guide(chans):
        got = api.guide([c["tmsId"] for c in chans[:40]])
        if not got:
            raise ApiError("empty")
        return True, "%d channels" % len(got)

    def stream(chans):
        opened = api.live_stream(chans[0]["id"])
        try:
            if api.stop():
                raise NoAnswer("Kodi is closing")
            r = api.s.get(opened["manifest_url"], timeout=api.timeout)
            if not r.ok or b"<MPD" not in r.content:
                raise ApiError("manifest: HTTP %d" % r.status_code)
        finally:
            back = api.release(opened["aegis"])
        return True, "opens%s" % ("" if back else ", not given back" if opened["aegis"] else ", no session to give back")

    def on_demand():
        folders, titles = api.on_demand()
        if not folders and not titles:
            raise ApiError("empty")
        return True, "%d sections" % len(folders)

    def dvr():
        if not api.has_dvr():
            return True, "not in the plan"
        return True, "%d recordings or series" % len(api.recordings())

    try:
        if not api.signed_in:
            lines.append("Not signed in")
        elif step("Sign-in", account):
            chans = step("Channels", channels)
            if chans:
                step("Guide", lambda: guide(chans))
                step("Live stream", lambda: stream(chans))
            step("On Demand", on_demand)
            step("Cloud DVR", dvr)
            step("Search", lambda: (True, "%d titles" % len(api.search("news")[1])))
    except KeyboardInterrupt:
        lines.append("Canceled")
    lines += ["", "%d failed, Kodi's log has the details" % failed[0] if failed[0] else "No problem found"]
    return failed[0], "\n".join(lines)
