"""Login: a code from Google, typed in on another device (lib/oauth).

There is no email and password way: Google does not let an add-on sign in
with one. There was briefly a QR code to scan, with the code in its link, and
it saved nothing: Google shows a ``?user_code=`` back to be confirmed and then
asks for it to be typed all the same, in every form of the link there is
(tried with live codes, 2027-01-02).
"""

import re
import time

import xbmc
import xbmcgui

from . import api, auth, epg, kodiutils, oauth

# Google's codes last half an hour. Used only if its answer does not say.
LIFETIME = 1800
INTERVAL = 5
MAX_INTERVAL = 30


def _page(started):
    """The address to type, without the part nobody needs to."""
    return re.sub(r"^https?://(www\.)?", "",
                  started.get("verification_url") or oauth.DEVICE_PAGE)


class CodeDialog(object):
    """The code to type in, in Kodi's own progress dialog."""

    def __init__(self, started):
        self.text = kodiutils.localize(30109).format(
            url=_page(started), code=started["user_code"])
        self.dialog = xbmcgui.DialogProgress()
        self.dialog.create(kodiutils.localize(30111), self.text)

    def update(self, left, lifetime):
        self.dialog.update(int(100 * left / lifetime), self.text)

    def given_up(self):
        return self.dialog.iscanceled()

    def done(self):
        self.dialog.close()


def run():
    """Login, in the menu and in the settings. True once signed in."""
    client_id, secret = oauth.credentials()
    if not client_id:
        # Trimmed to what someone has to do, in the order they do it. The
        # long version was four sentences of reassurance around two
        # instructions and arrived cut off in the ok box.
        kodiutils.ok_dialog(
            "Signing in needs a Google API project. None was found.\n\n"
            "Easiest: set up the YouTube add-on (plugin.video.youtube) as "
            "its instructions describe. This add-on reuses that project "
            "automatically -- nothing to paste, and none of its quota is "
            "spent.\n\n"
            "Otherwise, at console.cloud.google.com:\n"
            "1. Enable the YouTube Data API v3.\n"
            "2. Create an OAuth client ID, type \"TVs and Limited Input "
            "devices\".\n"
            "3. Paste the ID and secret into this add-on's settings, under "
            "Account.",
            "Nothing to sign in with")
        return False

    try:
        while True:
            token = _wait_for_code(client_id, secret)
            if token is not None:
                break
            if not xbmcgui.Dialog().yesno(kodiutils.ADDON_NAME,
                                          kodiutils.localize(30110)):
                return False
    except oauth.OAuthError as exc:
        kodiutils.ok_dialog(str(exc), "Could not sign in")
        return False
    return bool(token) and _keep(token)


def _wait_for_code(client_id, secret):
    """Show a code until it is claimed. The token, False if given up, None if
    the code ran out.

    Counted on a monotonic clock, since setting the time is exactly what a box
    does in its first minutes on the network.
    """
    started = oauth.request_code(client_id)
    lifetime = int(started.get("expires_in") or LIFETIME)
    interval = int(started.get("interval") or INTERVAL)
    monitor, shown = xbmc.Monitor(), CodeDialog(started)
    begun = time.monotonic()
    poll_at = begun + interval
    try:
        while True:
            left = lifetime - (time.monotonic() - begun)
            if left <= 0:
                return None
            shown.update(left, lifetime)
            if monitor.waitForAbort(0.5) or shown.given_up():
                return False
            if time.monotonic() < poll_at:
                continue
            answer = oauth.poll_token(client_id, secret,
                                      started["device_code"])
            if answer == oauth.EXPIRED:
                return None
            if answer == oauth.SLOW_DOWN:
                interval = min(interval + 5, MAX_INTERVAL)
            elif answer != oauth.PENDING:
                return answer
            poll_at = time.monotonic() + interval
    finally:
        shown.done()


def _keep(token):
    """Keep the token if YouTube TV answers to it.

    It is put straight to work fetching the account's own lineup: a stored
    credential that silently fails is worse than none. Login is in the
    settings too, so there may already be one that works, and that one comes
    back when the new one is turned away.
    """
    before = oauth.load()
    oauth.save(token)
    ok, message, client_name = _verify()
    if not ok:
        oauth.restore(before)
        kodiutils.ok_dialog(
            "Google signed us in, but no client identity got a lineup from "
            "that token:\n\n%s\n\nThe token has been discarded. Check the "
            "account authorised is the one with the YouTube TV "
            "subscription." % message,
            "YouTube TV does not accept this")
        return False
    # Remember which identity answered, so every later call makes the request
    # that works rather than the one that does not.
    oauth.save(token, client_name=client_name)
    kodiutils.notify(message)
    return True


def _verify():
    """Ask YouTube TV for the lineup with the bearer token, as each client.

    One refusal is not an answer. A device-code token is minted for a
    limited-input client, so being turned away while claiming to be the *web*
    player says only that -- and the first run of this came back
    "INVALID_ARGUMENT: Request contains an invalid argument", which is what a
    malformed request looks like rather than what a rejected credential looks
    like. So every identity the addon knows is tried and the outcomes are
    reported together; the TV ones are the ones OAuth would plausibly suit.
    """
    try:
        client = api.Api()
    except auth.AuthError as exc:
        return False, str(exc), ""

    order = ["TVHTML5_UNPLUGGED", "TV_UNPLUGGED_ANDROID", "TV_UNPLUGGED_CAST",
             "ANDROID_UNPLUGGED", "IOS_UNPLUGGED", "WEB_UNPLUGGED"]
    tried = []
    for name in order:
        if name not in api.UNPLUGGED_CLIENTS:
            continue
        try:
            stations = epg.parse_epg(client.epg(hours=2, client_name=name))
        except Exception as exc:
            tried.append("%s: %s" % (name, str(exc)[:160]))
            kodiutils.log("oauth probe: %s refused -- %s" % (name, exc))
            continue
        if stations:
            kodiutils.log("oauth probe: %s answered with %d station(s)"
                          % (name, len(stations)))
            return True, ("Signed in. %d channels in your lineup."
                          % len(stations)), name
        tried.append("%s: answered, but with an empty lineup" % name)
        kodiutils.log("oauth probe: %s answered with an empty lineup" % name)
    return False, "\n".join(tried), ""
