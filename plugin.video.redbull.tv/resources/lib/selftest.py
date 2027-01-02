# -*- coding: utf-8 -*-
# GNU General Public License v3.0 (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)
"""Settings > Test connection: does the add-on work here, with this sign-in?

Uses the add-on's own classes (RedBullTV, Account). It changes nothing: no My
List change, no progress saved, no new sign-in (a stream's playlist is read
once). Only when chosen (asked first, addon.test_connection) it also plays
the video muted for a few seconds through the add-on's own play route; that
play is marked as a test (kodiutils.SELFTEST_PLAY), so the route asks no
resume question and saves no progress to the Red Bull account. The report holds counts, HTTP codes and
error types only, no titles, names, e-mail, tokens or addresses; the full
errors go to Kodi's log. No dialogs here.
"""

from __future__ import absolute_import, division, unicode_literals

import platform
import time

import xbmc
import xbmcaddon
import xbmcgui

ADDON_ID = 'plugin.video.redbull.tv'
LIVE = 'linear-borb'                     # World of Red Bull, the main 24/7 channel
# selftest=1 gives the test play an address of its own: Kodi keeps resume points
# per address, and this short play must not clear the one of the title itself.
PLAY_URL = 'plugin://plugin.video.redbull.tv/play/{uid}?selftest=1'   # addon.play_uid's route
START_WAIT = 30     # seconds for the play route to resolve and the picture to start
PLAY_SECONDS = 4    # of picture, moving on


class Canceled(Exception):
    pass


class Problem(RuntimeError):
    """A failure with a short, fixed reason that is safe to show."""


class Skipped(Exception):
    """A step that could not run here (not a failure): its text is shown."""


def _detail(exc):
    """What the log may hold of an error: the test's own text, or the HTTP status.
    A request's own text can hold signed addresses, tokens and logins."""
    if isinstance(exc, Problem):
        return str(exc)
    return getattr(getattr(exc, 'response', None), 'status_code', None) or ''


class Report(object):

    def __init__(self, on_step):
        self.lines, self.failed, self.on_step = [], 0, on_step

    def note(self, text):
        self.lines.append(text)

    def step(self, name, function):
        """function returns (result, short text). Returns the result, or None when it failed."""
        if not self.on_step(name):
            raise Canceled
        start = time.monotonic()
        try:
            result, text = function()
        except Canceled:
            raise
        except Skipped as exc:
            self.lines.append('--  {name}: {exc}'.format(name=name, exc=exc))
            return None
        except Exception as exc:  # pylint: disable=broad-except
            # An error's own text can hold addresses and tokens: neither shown nor logged
            xbmc.log('[{id}] test, {name}: {type} {exc}'.format(id=ADDON_ID, name=name, type=type(exc).__name__,
                                                              exc=_detail(exc)), xbmc.LOGWARNING)
            self.failed += 1
            # A Problem's reason is a fixed text; anything else shows its type only
            reason = str(exc) if isinstance(exc, Problem) else type(exc).__name__
            self.lines.append('[COLOR red]FAIL[/COLOR]  {name}: {reason}'.format(name=name, reason=reason))
            return None
        spent = time.monotonic() - start
        self.lines.append('[COLOR limegreen]OK[/COLOR]  {name}: {text} ({spent:.1f} s)'.format(
            name=name, text=text, spent=spent))
        return result


def version_of(addon_id):
    try:
        return xbmcaddon.Addon(addon_id).getAddonInfo('version')
    except RuntimeError:
        return 'not installed'


def run(on_step, redbull, profile, with_playback=False):
    """redbull: the add-on's RedBullTV; profile: its profile folder (the saved sign-in).
    with_playback: also play the video for a few seconds.
    Returns (number of failures, text). on_step(name) shows the progress, it returns False to stop."""
    report = Report(on_step)
    report.note('Red Bull TV {version}'.format(version=version_of(ADDON_ID)))
    report.note('Kodi {kodi}, {system} {machine}'.format(kodi=xbmc.getInfoLabel('System.BuildVersion'),
                                                       system=platform.system(), machine=platform.machine()))
    report.note('InputStream Adaptive {isa}, Widevine: not needed (clear HLS)'.format(
        isa=version_of('inputstream.adaptive')))
    report.note('IPTV Manager {iptv}'.format(iptv=version_of('service.iptv.manager')))
    report.note('')
    canceled = False
    uid = stream = None
    try:
        report.step('Login', lambda: check_login(profile))
        if report.step('Red Bull session', lambda: check_session(redbull)):
            rows = report.step('Main list', lambda: check_main_list(redbull))
            if rows:
                item = report.step('Titles in a row', lambda: check_row(redbull, rows))
                if item:
                    if report.step('Details', lambda: check_details(redbull, item)):
                        uid = play_uid(item)
                        stream = report.step('Stream address', lambda: check_stream(redbull, uid))
            report.step('Live TV channels', lambda: check_channels(redbull))
            report.step('Live stream address', lambda: check_stream(redbull, LIVE))
            report.step('TV guide', lambda: check_guide(redbull))
        # Last: it plays the video whose stream address answered
        if not with_playback:
            report.note('--  Playback: not tested (not chosen)')
        elif stream:
            report.step('Playback', lambda: check_playback(uid, on_step))
        else:
            report.note('--  Playback: not tested (no stream address)')
    except Canceled:
        report.note('Canceled')
        canceled = True
    report.note('')
    if report.failed:
        report.note('{n} failed, the log of Kodi has the details'.format(n=report.failed))
    elif not canceled:
        report.note('No problem found')
    return report.failed, '\n'.join(report.lines)


# ---------------------------------------------------------------- steps

def check_login(profile):
    from account import Account, SignInError
    account = Account(profile)
    if not account.signed_in():
        return True, 'not signed in, anonymous'
    try:
        # Read-only: My List's ids, with the saved tokens (renewed when due, as for any other page)
        account.my_list_ids()
    except SignInError:
        if not account.signed_in():          # Red Bull refused the refresh token: the add-on signed out
            raise Problem('Red Bull refuses the saved login, log in again')
        raise Problem('My List does not answer with the saved sign-in')
    return True, 'signed in, My List answers'


def check_session(redbull):
    if not redbull.token:
        raise Problem('no session token')
    return True, 'session token received'


def check_main_list(redbull):
    rows = [row for row in redbull.get_page(redbull.HOME) if not row['account']]
    if not rows:
        raise Problem('Discover has no rows')
    return rows, '{n} rows in Discover'.format(n=len(rows))


def play_uid(item):
    """What the add-on plays for a list item (as generate_list_item decides): a
    film's page plays its film, a playable item itself."""
    uid = item.get('id') or ''
    base = uid[5:] if uid.startswith('page:') else uid
    kind = base.split(':')[2] if base.count(':') >= 3 else ''
    if kind == 'films':
        return base
    return uid if item.get('playable') or item.get('action') == 'play' else None


def check_row(redbull, rows):
    """The first of the first rows that has something to play."""
    for row in rows[:5]:
        items = redbull.get_row(row['id'])['items']
        playable = [i for i in items if play_uid(i)]
        if playable:
            return playable[0], '{n} titles, {p} to play'.format(n=len(items), p=len(playable))
    raise Problem('nothing to play in the first rows')


def check_details(redbull, item):
    page = redbull.get_content(redbull.get_product_url(item['id']))
    if not (page.get('title') or page.get('label')):
        raise Problem('no details in the answer')
    return True, 'details arrive'          # Not the title


def check_stream(redbull, uid):
    """One GET of the playlist the add-on hands to Kodi; nothing is played."""
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    try:
        response = urlopen(Request(redbull.get_play_url(uid)), timeout=20)
    except HTTPError as exc:
        raise Problem('HTTP {code}'.format(code=exc.code))
    head = response.read(200).decode('utf-8', 'replace').lstrip()
    if not head.startswith('#EXTM3U'):
        raise Problem('the answer is not an HLS playlist')
    return True, 'HLS manifest, {code}'.format(code=response.getcode())


def check_channels(redbull):
    channels = redbull.get_live_channels()
    if not channels:
        raise Problem('no channels')
    return True, '{n} channels'.format(n=len(channels))


def check_guide(redbull):
    guide = redbull.get_iptv_epg()
    programmes = sum(len(p) for p in guide.values())
    if not programmes:
        raise Problem('no programmes')
    return True, '{c} channels, {p} programmes'.format(c=len(guide), p=programmes)


def _wait(monitor, seconds, done, on_step=None):
    """Polls done() every half second; returns its first true value, or None.
    Kodi stopping, or Cancel on the progress dialog, raises Canceled."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = done()
        if value:
            return value
        if monitor.waitForAbort(0.5) or (on_step and not on_step('Playback')):
            raise Canceled
    return None


def _moved_on(player):
    """A done() for _wait: true once the position is PLAY_SECONDS past the
    lowest it has been while playing (a position can jump back as it starts)."""
    lowest = [None]

    def done():
        if not player.isPlayingVideo():
            return False
        try:
            now = player.getTime()
        except RuntimeError:
            return False
        if lowest[0] is None or now < lowest[0]:
            lowest[0] = now
        return now - lowest[0] >= PLAY_SECONDS
    return done


def check_playback(uid, on_step=None):
    """Plays the video muted for a few seconds through the add-on's own play
    route (addon.play_uid), then stops it. The play is marked as a test, so the
    route asks no resume question and saves no progress to the account."""
    from kodiutils import SELFTEST_PLAY
    player = xbmc.Player()
    if player.isPlaying():
        raise Skipped('skipped, Kodi is playing something')
    monitor = xbmc.Monitor()
    home = xbmcgui.Window(10000)
    muted = xbmc.getCondVisibility('Player.Muted')
    if not muted:
        xbmc.executebuiltin('Mute')
    home.setProperty(SELFTEST_PLAY, '1')
    try:
        url = PLAY_URL.format(uid=uid)
        kind = uid.split(':')[2] if uid.count(':') >= 3 else ''
        # A typed item: Kodi 22 refuses an untyped one
        item = xbmcgui.ListItem(path=url, offscreen=True)
        item.getVideoInfoTag().setMediaType('movie' if kind == 'films' else 'video')
        item.setProperty('IsPlayable', 'true')
        player.play(url, item)
        if not _wait(monitor, START_WAIT, player.isPlayingVideo, on_step):
            raise Problem('did not start within {s} s'.format(s=START_WAIT))
        if not _wait(monitor, START_WAIT + PLAY_SECONDS, _moved_on(player), on_step):
            raise Problem('started, but the position did not move on')
    finally:
        if player.isPlaying():
            player.stop()
        _wait(monitor, 5, lambda: not player.isPlaying())
        home.clearProperty(SELFTEST_PLAY)
        if not muted:
            xbmc.executebuiltin('Mute')
    return True, 'played {s} s (HLS, InputStream Adaptive)'.format(s=PLAY_SECONDS)
