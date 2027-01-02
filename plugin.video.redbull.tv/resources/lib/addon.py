# -*- coding: utf-8 -*-
# GNU General Public License v3.0 (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)
""" Addon code """

from __future__ import absolute_import, division, unicode_literals

import base64
import logging
import time
from urllib.parse import quote, unquote

import routing

import xbmc

import kodilogging
from kodiutils import (addon_fanart, addon_icon, addon_name, addon_path, addon_profile, get_search_string, has_addon, set_video_info,
                       localize, ok_dialog, play, selftest_playing, show_listing, TitleItem)

from redbull import RedBullTV

kodilogging.config()
plugin = routing.Plugin()  # pylint: disable=invalid-name
redbull = RedBullTV()  # pylint: disable=invalid-name

_LOGGER = logging.getLogger('addon')
COLLECTION = 1
PRODUCT = 2
PAGE_SIZE = 20


@plugin.route('/')
def index():
    """ Show the main menu """
    listing = [
        TitleItem(
            title=localize(30010),  # Live TV: the 24/7 channels
            path=plugin.url_for(live_channels),
            art_dict=dict(
                icon='DefaultMovieTitle.png',
                fanart=addon_fanart(),
                poster=addon_icon()
            ),
            info_dict=dict(
                plot=localize(30228),
            ),
        ),
        TitleItem(
            title=localize(30011),  # A-Z
            path=plugin.url_for(browse_page, redbull.HOME),
            art_dict=dict(
                icon='DefaultMovieTitle.png',
                fanart=addon_fanart(),
                poster=addon_icon()
            )
        ),
        TitleItem(
            title=localize(30012),  # A-Z
            path=plugin.url_for(browse_collection, 'playlists::d554f1ca-5a8a-4d5c-a562-419185d57979'),
            art_dict=dict(
                icon='DefaultMovieTitle.png',
                fanart=addon_fanart(),
                poster=addon_icon()
            )
        ),
        TitleItem(
            title=localize(30015),  # Shows
            path=plugin.url_for(browse_page, 'shows'),
            art_dict=dict(icon='DefaultTVShows.png', fanart=addon_fanart(), poster=addon_icon())
        ),
        TitleItem(
            title=localize(30016),  # Films
            path=plugin.url_for(browse_page, 'films'),
            art_dict=dict(icon='DefaultMovies.png', fanart=addon_fanart(), poster=addon_icon())
        ),
        TitleItem(
            title=localize(30017),  # Calendar
            path=plugin.url_for(browse_page, 'calendar'),
            art_dict=dict(icon='DefaultYear.png', fanart=addon_fanart(), poster=addon_icon())
        ),
        TitleItem(
            title=localize(30013),  # A-Z
            path=plugin.url_for(browse_page, 'events'),
            art_dict=dict(
                icon='DefaultMovieTitle.png',
                fanart=addon_fanart(),
                poster=addon_icon()
            )
        )
    ]

    if has_addon('plugin.video.youtube'):
        listing.append(TitleItem(
            title='YouTube',  # A-Z
            path='plugin://plugin.video.youtube/channel/UCblfuW_4rakIf2h6aqANefA/',
            art_dict=dict(
                icon='DefaultMovieTitle.png',
                fanart=addon_fanart(),
                poster=addon_icon()
            )
        ))

    from account import Account
    if Account(addon_profile()).signed_in():
        listing.append(TitleItem(title=localize(30044), path=plugin.url_for(my_list),
                                 art_dict=dict(icon='DefaultFavourites.png', fanart=addon_fanart(), poster=addon_icon())))
        listing.append(TitleItem(title=localize(30045), path=plugin.url_for(continue_watching),
                                 art_dict=dict(icon='DefaultInProgressShows.png', fanart=addon_fanart(), poster=addon_icon())))
        listing.append(TitleItem(title=localize(30031), path=plugin.url_for(account_sign_out), is_action=True,
                                 art_dict=dict(icon='DefaultUser.png', fanart=addon_fanart(), poster=addon_icon())))
    else:
        listing.append(TitleItem(title=localize(30030), path=plugin.url_for(account_sign_in), is_action=True,
                                 art_dict=dict(icon='DefaultUser.png', fanart=addon_fanart(), poster=addon_icon()),
                                 info_dict=dict(plot=localize(30032))))

    listing.append(TitleItem(
        title=localize(30014),  # A-Z
        path=plugin.url_for(search),
        art_dict=dict(
            icon='DefaultMovieTitle.png',
            fanart=addon_fanart(),
            poster=addon_icon()
        )
    ))

    # Not cached: the menu changes when signing in or out.
    show_listing(listing, content='videos', sort=['unsorted'], cache=False)


def _refresh_menu():
    """ Redraw the menu. In a listing an older version made, Login was a
    folder: Kodi ignores a refresh asked for while it still loads that. """
    if plugin.handle < 0:
        xbmc.executebuiltin('Container.Refresh')
    else:
        xbmc.executebuiltin('AlarmClock(redbulltv-refresh,Container.Refresh,00:02,silent)')


def _end_action():
    """ After an action that an older version's listing opened as a folder:
    say there is none, or Kodi keeps waiting for it. """
    if plugin.handle >= 0:
        import xbmcplugin
        xbmcplugin.endOfDirectory(plugin.handle, succeeded=False, updateListing=False, cacheToDisc=False)


@plugin.route('/account/sign-in')
def account_sign_in():
    """ Login: asks which way, then does it. An emailed code typed in Kodi
    (like redbull.com), or an activation code typed in on a phone or scanned
    (like the Android TV app). If the email way meets a captcha (Kodi cannot
    show one), it offers the device code. """
    import xbmcgui
    try:
        way = xbmcgui.Dialog().contextmenu([localize(30042), localize(30043), localize(30056)])
        if way == 0:
            if _email_sign_in() == 'captcha' and xbmcgui.Dialog().yesno(addon_name(), localize(30041)):
                _activation_sign_in(CodeDialog)
        elif way > 0:
            _activation_sign_in(CodeDialog if way == 1 else _qr_window)
    finally:
        _end_action()


def _signed_in(account, answer):
    import xbmcgui
    account.store(answer)
    _LOGGER.info('signed in; id_token claims: %s', sorted(account.user()))
    xbmcgui.Dialog().notification(addon_name(), localize(30036), addon_icon(), 5000)
    _refresh_menu()


def _email_sign_in():
    """ Ask the email, Red Bull emails a code, ask the code. Returns
    'captcha' if Red Bull wants one. """
    import xbmcgui
    from account import Account, EmailSignIn, SignInError
    dialog = xbmcgui.Dialog()
    account = Account(addon_profile())
    email = dialog.input(localize(30038), defaultt=account.state.get('email', ''), type=xbmcgui.INPUT_ALPHANUM)
    email = (email or '').strip()
    if '@' not in email:
        return None
    flow = EmailSignIn()
    try:
        flow.start(email)
    except SignInError as exc:
        _LOGGER.error('sign-in, email step: %s %s', exc, getattr(flow, 'last', ('', ''))[:2])
        if str(exc) == 'captcha':
            return 'captcha'
        ok_dialog(localize(30220), localize(30221))
        return None
    except Exception as exc:  # pylint: disable=broad-except
        _LOGGER.error('sign-in, email step: %s', exc)
        ok_dialog(localize(30220), localize(30221))
        return None
    for _ in range(3):
        code = dialog.input(localize(30039, email=email), type=xbmcgui.INPUT_NUMERIC)
        if not code:
            return None
        try:
            answer = flow.finish(code)
        except SignInError as exc:
            _LOGGER.info('sign-in, code step: %s', exc)
            ok_dialog(localize(30220), localize(30040))
            continue
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.error('sign-in, code step: %s', exc)
            ok_dialog(localize(30220), localize(30221))
            return None
        answer['email'] = email
        _signed_in(account, answer)
        return None
    return None


class CodeDialog:
    """ Device Code: the code to type in, in Kodi's own progress dialog. """

    def __init__(self, code):
        from xbmcgui import DialogProgress
        self.text = localize(30060, page=code['url'].split('://', 1)[-1].split('?', 1)[0], code=code['token'])
        self.dialog = DialogProgress()
        self.dialog.create(localize(30043), self.text)

    def update(self, left, lifetime):
        self.dialog.update(int(100 * left / lifetime), self.text)

    def given_up(self):
        return self.dialog.iscanceled()

    def done(self):
        self.dialog.close()


def _qr_window(code):
    """ QR Code: a card with a picture to scan, over whatever
    Kodi is showing; it opens the page with the code filled in. Back gives
    up. Laid out on 1280x720, which Kodi scales. """
    import os
    import xbmcgui

    class QrWindow(xbmcgui.WindowDialog):
        BACK = (9, 10, 92)                       # parent folder, previous menu, back

        def __init__(self):
            super().__init__()
            self.cancelled = False
            os.makedirs(addon_profile(), exist_ok=True)
            # A name of its own: Kodi keeps showing the first picture of a name
            self.image = os.path.join(addon_profile(), 'login-%d.png' % int(time.time() * 1000))
            if code.get('link'):
                import qr
                qr.png(code['link'], self.image)
            else:
                with open(self.image, 'wb') as handle:
                    handle.write(base64.b64decode(code['qrcode'].split(',', 1)[1]))
            # One white square, stretched and tinted, is every plain shape here
            white = os.path.join(addon_path(), 'resources', 'media', 'white.png')

            def box(left, top, width, height, color):
                return xbmcgui.ControlImage(left, top, width, height, white, colorDiffuse=color)

            def line(top, height, text, color):
                # 2 centres it across, 4 down
                return xbmcgui.ControlLabel(390, top, 500, height, text, font='font13', textColor=color, alignment=2 | 4)
            self.clock = line(608, 42, '', 'FFBBBBBB')
            self.addControls([
                box(0, 0, 1280, 720, '99000000'), box(390, 60, 500, 600, 'FF1C1C1C'), box(390, 60, 500, 58, 'FFDB0A40'),
                line(60, 58, localize(30057), 'FFFFFFFF'), xbmcgui.ControlImage(405, 133, 470, 470, self.image),
                self.clock])
            self.show()

        def onAction(self, action):  # pylint: disable=invalid-name
            if action.getId() in self.BACK:
                self.cancelled = True

        def update(self, left, _lifetime):
            self.clock.setLabel(localize(30058, time='%d:%02d' % divmod(int(left), 60)))

        def given_up(self):
            return self.cancelled

        def done(self):
            self.close()
            try:
                os.remove(self.image)            # it holds the code
            except OSError:
                pass

    return QrWindow()


CODE_EVERY = 3      # seconds between asking whether the code was entered


def _wait_for_code(account, screen):
    """ Show a new code until it is entered: Red Bull's answer, False if given
    up, None if it ran out. Counted on a clock that setting the time does not
    move. """
    from account import SignInError
    code = account.new_code()
    lifetime = code['expires'] - time.time()
    if not 0 < lifetime < 3600:                  # this device's clock is off
        lifetime = 900
    monitor, shown = xbmc.Monitor(), screen(code)
    began = asked = time.monotonic()
    try:
        while True:
            left = lifetime - (time.monotonic() - began)
            if left <= 0:
                return None
            shown.update(left, lifetime)
            if monitor.waitForAbort(0.5) or shown.given_up():
                return False
            if time.monotonic() - asked < max(CODE_EVERY, code.get('interval', 0)):
                continue
            try:
                answer = account.poll(code)
                if answer:
                    return answer
            except SignInError as exc:
                if 'access_denied' in str(exc) or 'expired_token' in str(exc):
                    return None
                _LOGGER.info('activation poll: %s', str(exc)[:10])
            except Exception as exc:  # pylint: disable=broad-except
                _LOGGER.info('activation poll: %s', type(exc).__name__)      # asked again soon
            asked = time.monotonic()
    finally:
        shown.done()


def _activation_sign_in(screen):
    """ Login with a code, typed in on Red Bull's website or scanned. """
    import xbmcgui
    from account import Account, describe
    account = Account(addon_profile())
    try:
        while True:
            answer = _wait_for_code(account, screen)
            if answer is not None:
                break
            if not xbmcgui.Dialog().yesno(addon_name(), localize(30061)):
                return
    except Exception as exc:  # pylint: disable=broad-except
        _LOGGER.error('activation code: %s', type(exc).__name__)
        ok_dialog(localize(30220), localize(30221))
        return
    if answer:
        _LOGGER.info('activation claimed; answer shape: %s', describe(answer))
        if answer.get('refresh_token') or answer.get('id_token'):
            _signed_in(account, answer)
        else:
            # Claimed, but with no token My List and Continue watching can
            # use: saying 'signed in' would leave every account call failing.
            ok_dialog(localize(30220), localize(30059))


@plugin.route('/account/sign-out')
def account_sign_out():
    import xbmcgui
    from account import Account
    signed_out = xbmcgui.Dialog().yesno(addon_name(), localize(30037))
    if signed_out:
        Account(addon_profile()).sign_out()
    _end_action()
    if signed_out:
        _refresh_menu()


_SIGNED_IN = []


def _account():
    """ The Account if signed in (else None), read once per call (run()
    clears it). """
    if not _SIGNED_IN:
        from account import Account
        account = Account(addon_profile())
        _SIGNED_IN.append(account if account.signed_in() else None)
    return _SIGNED_IN[0]


def _show_cards(rail, in_my_list=False):
    """ A rail from redbull.tv's data services (My List, Continue watching):
    cards carry the same fields as the catalogue's items. """
    from xbmcplugin import addDirectoryItem, endOfDirectory, setContent
    setContent(plugin.handle, 'videos')
    cards = rail.get('cards') or []
    if not cards:
        ok_dialog(localize(30222), localize(30046))
        endOfDirectory(plugin.handle, succeeded=False)
        return
    for card in cards:
        list_item = generate_list_item(redbull.card_item(card), PRODUCT, in_my_list=in_my_list)
        addDirectoryItem(handle=plugin.handle, url=list_item.getPath(), listitem=list_item,
                         isFolder=('/play/' not in list_item.getPath()))
    endOfDirectory(plugin.handle, cacheToDisc=False)


def _account_call(what, call, *args):
    """ (True, answer), or (False, None) after telling the person it failed. """
    try:
        return True, call(*args)
    except Exception as exc:  # pylint: disable=broad-except
        _LOGGER.error('%s: %s', what, exc)
        ok_dialog(localize(30220), localize(30221))
        return False, None


@plugin.route('/mylist')
def my_list():
    rail = _account_call('my list', _account().my_list)[1] if _account() else None
    if rail is None:
        from xbmcplugin import endOfDirectory
        endOfDirectory(plugin.handle, succeeded=False)
        return
    _show_cards(rail, in_my_list=True)


@plugin.route('/continue')
def continue_watching():
    rail = _account_call('continue watching', _account().continue_watching)[1] if _account() else None
    if rail is None:
        from xbmcplugin import endOfDirectory
        endOfDirectory(plugin.handle, succeeded=False)
        return
    _show_cards(rail)


@plugin.route('/mylist/add/<uid>')
def my_list_add(uid):
    import xbmcgui
    if _account() and _account_call('add to my list', _account().add_to_list, uid)[0]:
        xbmcgui.Dialog().notification(addon_name(), localize(30049), addon_icon(), 3000)


@plugin.route('/mylist/remove/<uid>')
def my_list_remove(uid):
    import xbmcgui
    if _account() and _account_call('remove from my list', _account().remove_from_list, uid)[0]:
        xbmcgui.Dialog().notification(addon_name(), localize(30050), addon_icon(), 3000)
        xbmc.executebuiltin('Container.Refresh')


@plugin.route('/test_connection')
def test_connection():
    """ Settings > Test connection: checks what the add-on needs and shows a
    report without private data (selftest.py); asks first whether to also play
    a video for a few seconds. Not a folder: nothing to end. """
    import xbmcgui
    import selftest
    name = localize(30881)
    # Playing is only done when chosen; a cancelled dialog answers False too
    with_playback = xbmcgui.Dialog().yesno(name, localize(30883))
    progress = xbmcgui.DialogProgress()
    progress.create(name)
    steps, monitor = [], xbmc.Monitor()

    def stopped():
        return monitor.abortRequested() or progress.iscanceled()

    def on_step(step):
        steps.append(step)
        progress.update(min(95, len(steps) * 12), step)
        return not stopped()

    try:
        failed, report = selftest.run(on_step, redbull, addon_profile(), with_playback=with_playback)
    finally:
        progress.close()
    if monitor.abortRequested():            # Kodi is quitting: no report window
        return
    xbmc.log('[{id}] test, {n} failed:\n{report}'.format(id=selftest.ADDON_ID, n=failed, report=report), xbmc.LOGINFO)
    xbmcgui.Dialog().textviewer(name, report, usemono=True)


@plugin.route('/iptv/play')
def iptv_play():
    play_uid('linear-borb')


@plugin.route('/live')
def live_channels():
    """ The 24/7 channels """
    listing = [TitleItem(
        title=title,
        path=plugin.url_for(iptv_play) if uid == 'linear-borb' else plugin.url_for(play_uid, uid=uid),
        art_dict=dict(icon='DefaultTVShows.png', fanart=addon_fanart(), poster=addon_icon()),
        info_dict=dict(plot=localize(30018, channel=title)),
        prop_dict=dict(IsLive='true'),
        is_playable=True,
    ) for uid, title in redbull.get_live_channels()]
    show_listing(listing, content='videos', sort=['unsorted'])


@plugin.route('/iptv/channels')
def iptv_channels():
    """ Generate channel data for the Kodi PVR integration """
    from iptvmanager import IPTVManager
    IPTVManager(int(plugin.args['port'][0])).send_channels()  # pylint: disable=too-many-function-args


@plugin.route('/iptv/epg')
def iptv_epg():
    """ Generate EPG data for the Kodi PVR integration """
    from iptvmanager import IPTVManager
    IPTVManager(int(plugin.args['port'][0])).send_epg()  # pylint: disable=too-many-function-args


@plugin.route('/play/<uid>')
def play_uid(uid):
    account = _account()
    kind = uid.split(':')[2] if uid.count(':') >= 3 else ''
    tracked = account and kind not in ('video-channels', 'linear-streams', '')
    if selftest_playing():
        # Test connection's play (kodiutils.SELFTEST_PLAY): no resume
        # question (it starts at 0) and no progress saved to the account
        tracked = False
    start = 0
    if tracked:
        # Resume where redbull.tv says it was left (as its own player does).
        try:
            mark = account.bookmark(uid)
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.info('bookmark: %s', exc)
            mark = {}
        position = (mark.get('playhead') or 0) / 1000.0
        if position > 10 and not mark.get('isComplete'):
            import xbmcgui
            choice = xbmcgui.Dialog().contextmenu([localize(30051, time=_clock(position)), localize(30052)])
            if choice < 0:
                import xbmcplugin
                xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem(offscreen=True))
                return
            start = position if choice == 0 else 0
    try:
        url = redbull.get_play_url(uid)          # may need a new session token
    except IOError as exc:
        _LOGGER.error('play %s: %s', uid, exc)
        import xbmcgui
        import xbmcplugin
        ok_dialog(localize(30220), localize(30221))
        xbmcplugin.setResolvedUrl(plugin.handle, False, xbmcgui.ListItem(offscreen=True))
        return
    play(url)
    if tracked:
        _track_progress(account, uid, start)


def _clock(seconds):
    seconds = int(seconds)
    if seconds >= 3600:
        return '%d:%02d:%02d' % (seconds // 3600, seconds // 60 % 60, seconds % 60)
    return '%d:%02d' % (seconds // 60, seconds % 60)


def _track_progress(account, uid, start):
    """ While the video plays: seek to the resume point, then save how far it
    got to redbull.tv every 30 s and when it stops (Continue watching).
    Never for Test connection's play. """
    if selftest_playing():
        return
    player, monitor = xbmc.Player(), xbmc.Monitor()
    for _ in range(60):                          # up to 30 s to start
        try:
            if player.isPlayingVideo() and player.getTime() >= 0 and uid in player.getPlayingFile():
                break
        except RuntimeError:                     # between two videos, or stopped: look again
            pass
        if monitor.waitForAbort(0.5):
            return
    else:
        return
    if start:
        try:
            player.seekTime(start)
        except RuntimeError:
            return
    position, duration, last_sent = start, 0, time.time()
    while not monitor.abortRequested():
        try:
            if not player.isPlayingVideo() or uid not in player.getPlayingFile():
                break
            position, duration = player.getTime(), player.getTotalTime()
        except RuntimeError:                     # stopped between the calls
            break
        if duration and time.time() - last_sent >= 30:
            last_sent = time.time()
            _save_progress(account, uid, position, duration)
        if monitor.waitForAbort(1):
            return                               # Kodi is quitting: don't hold it up on the network
    # The wait also covers Kodi closing the player just before it signals the
    # exit: no new connection then, Kodi would wait for it.
    if duration and not monitor.waitForAbort(1):
        _save_progress(account, uid, position, duration)


def _save_progress(account, uid, position, duration):
    if selftest_playing():                       # Test connection's play is not saved
        return
    from account import Account
    if not Account(addon_profile()).signed_in():  # signed out while it played
        return
    try:
        account.save_progress(uid, position, duration)
    except Exception as exc:  # pylint: disable=broad-except
        _LOGGER.info('save progress: %s', exc)


def _page():
    try:
        return max(1, int(plugin.args.get('page', ['1'])[0]))
    except ValueError:
        return 1


@plugin.route('/collection/<uid>')
def browse_collection(uid):
    page = _page()
    build_menu(None, page, plugin.url_for(browse_collection, uid=uid, page=page + 1), content=lambda: redbull.get_row(uid, page))


@plugin.route('/product/<uid>')
def browse_product(uid):
    page = _page()
    build_menu(redbull.get_product_url(uid), page, plugin.url_for(browse_product, uid=uid, page=page + 1))


@plugin.route('/page/<uid>')
def browse_page(uid, extras=False):
    """ A page as Red Bull's apps lay it out: the home page (Discover), an
    event, a channel, an athlete. The v3 API has the same pages with fewer
    rows, or none; it is used when the catalogue has nothing. extras: as in build_menu. """
    from concurrent.futures import ThreadPoolExecutor
    from xbmcplugin import addDirectoryItem, endOfDirectory, setContent

    def links():
        try:
            found = redbull.get_links(uid)
        except IOError:
            return []
        return [link for link in found if not extras or not _plays_itself(link)]

    with ThreadPoolExecutor(1) as pool:
        # Only an event, a film and a show have buttons
        asked = pool.submit(links) if extras or ':event-' in uid else None
        try:
            rows = redbull.get_page(uid)
        except IOError as exc:
            _LOGGER.info('page %s: %s', uid, exc)
            rows = []
        buttons = asked.result() if asked else []
    rows = [row for row in rows if not row['account'] or _account()]
    if not rows:
        if extras:
            build_menu(redbull.get_product_url(uid), extras=True)
        else:
            browse_product('discover' if uid == redbull.HOME else uid)
        return
    if len(rows) == 1 and not buttons and not rows[0]['account']:
        browse_row(rows[0]['id'])
        return
    setContent(plugin.handle, 'videos')
    for list_item in [generate_list_item(link, PRODUCT) for link in buttons] + [_row_item(row) for row in rows]:
        addDirectoryItem(handle=plugin.handle, url=list_item.getPath(), listitem=list_item,
                         isFolder=('/play/' not in list_item.getPath()))
    endOfDirectory(plugin.handle, cacheToDisc=not any(row['account'] for row in rows))


def _plays_itself(link):
    """ A page's Play Film / Play Show button, which its entry in a list is already. """
    return link.get('action') in ('play', 'view') and 'trailer' not in (link.get('label') or '').lower()


def _row_item(row):
    """ A page's row as a folder, with the picture of its first title. """
    from xbmcgui import ListItem
    if row['account']:
        mine = row['account'] == 'favorites'
        list_item = ListItem(localize(30044 if mine else 30045), offscreen=True,
                             path=plugin.url_for(my_list if mine else continue_watching))
        list_item.setArt(dict(icon='DefaultFavourites.png' if mine else 'DefaultInProgressShows.png', fanart=addon_fanart()))
        return list_item
    list_item = ListItem('%s (%s)' % (row['label'].strip(), row['total']), path=plugin.url_for(browse_row, uid=row['id']),
                         offscreen=True)
    first = row['first']
    picture = redbull.get_image_url(first.get('id'), first['resources'], 'landscape') or addon_icon()
    list_item.setArt(dict(icon='DefaultFolder.png', thumb=picture, fanart=picture))
    return list_item


@plugin.route('/row/<uid>')
def browse_row(uid):
    """ A row of a page, from the catalogue. """
    page = _page()
    build_menu(None, page, plugin.url_for(browse_row, uid=uid, page=page + 1), content=lambda: redbull.get_row(uid, page))


@plugin.route('/extras/<uid>')
def browse_extras(uid):
    """ Trailer & related (films), Related (shows): from the context menu. """
    browse_page(uid, extras=True)


@plugin.route('/show/<uid>')
def browse_show(uid):
    """ A show's episodes: its season collections (listed by redbull.tv's
    catalogue, tv-api.redbull.com); one season opens straight on its
    episodes, several as Season 1, 2 ... """
    seasons = redbull.get_seasons(uid)
    if len(seasons) == 1:
        browse_collection(seasons[0][0])
    elif seasons:
        listing = [TitleItem(title=label, path=plugin.url_for(browse_collection, uid=sid),
                             art_dict=dict(icon='DefaultTVShows.png', fanart=addon_fanart())) for sid, label in seasons]
        show_listing(listing, content='tvshows', sort=['unsorted'])
    else:
        browse_product(uid)


@plugin.route('/notify')
def notify():
    """ A message for an item that cannot play yet. Passed as a query
    argument: a path part cannot hold '/', '?' or '#'. """
    ok_dialog(message=plugin.args.get('msg', [''])[0])


@plugin.route('/search')
def search():
    query = get_search_string()
    if query:
        search_results(query)


@plugin.route('/search/<query>')
def search_results_route(query):
    search_results(unquote(query))


def _kind(item):
    return item.get('content_type') or item.get('type')


def search_results(query, group=None):
    """ A search: each kind of result (Videos, Films, Shows, Events) as a
    folder, then the top results. """
    from xbmcplugin import addDirectoryItem, endOfDirectory, setContent
    setContent(plugin.handle, 'videos')
    try:
        collections = redbull.search(query).get('collections') or []
    except IOError:
        ok_dialog(localize(30220), localize(30221))
        return
    groups = []
    for col in collections:
        if col.get('collection_type') == 'top_results' or not col.get('items'):
            continue
        if all(_kind(i) == 'talent' for i in col['items']):
            col['label'] = localize(30062)       # Red Bull calls this one just 'Search'
        elif not col.get('collection_type'):
            continue
        groups.append(col)
    if group is not None:
        items = redbull.search_all(query, groups[int(group)]) if int(group) < len(groups) else []
        for item in items:
            list_item = generate_list_item(item, PRODUCT)
            addDirectoryItem(handle=plugin.handle, url=list_item.getPath(), listitem=list_item,
                             isFolder=('/play/' not in list_item.getPath()))
        endOfDirectory(plugin.handle)
        return
    from xbmcgui import ListItem
    for index, col in enumerate(groups):
        total = (col.get('meta') or {}).get('total') or len(col.get('items'))
        list_item = ListItem('{} ({})'.format(col.get('label'), total), offscreen=True)
        list_item.setArt(dict(icon='DefaultFolder.png', thumb=addon_icon()))
        addDirectoryItem(handle=plugin.handle, url=plugin.url_for(search_group, query=quote(query, safe=''), group=index),
                         listitem=list_item, isFolder=True)
    top = next((c for c in collections if c.get('collection_type') == 'top_results'), {})
    for item in redbull.search_all(query, top):
        list_item = generate_list_item(item, PRODUCT)
        addDirectoryItem(handle=plugin.handle, url=list_item.getPath(), listitem=list_item,
                         isFolder=('/play/' not in list_item.getPath()))
    endOfDirectory(plugin.handle)


@plugin.route('/search/<query>/<group>')
def search_group(query, group):
    """ The routing library neither escapes nor unescapes path parts: the
    query is escaped where the URL is built (a query like 'AC/DC'). """
    search_results(unquote(query), group)


def build_menu(items_url, page=1, next_url=None, extras=False, content=None):
    """ A page or collection. extras: a film's or show's page opened from the
    context menu: its trailer and related lists, without Play Film / Play
    Show (selecting the film or show already does that). content: gets the
    content, when it is not the v3 API's answer for items_url. """
    from xbmcplugin import addDirectoryItem, endOfDirectory, setContent
    setContent(plugin.handle, 'videos')
    list_items = []

    try:
        content = content() if content else redbull.get_content(items_url, page)
    except IOError:
        ok_dialog(localize(30220), localize(30221))  # Error getting data from Redbull server
        endOfDirectory(plugin.handle, succeeded=False)
        return

    if content.get('links'):
        for link in content.get('links'):
            if extras and _plays_itself(link):
                continue
            list_items.append(generate_list_item(link, PRODUCT))

    if content.get('collections'):
        collections = content.get('collections')
        if collections[0].get('collection_type') == 'top_results':  # Handle search results
            content['items'] = collections[0].get('items')
        else:
            for collection in collections:
                list_items.append(generate_list_item(collection, COLLECTION))

    if content.get('items'):
        for item in content.get('items'):
            list_items.append(generate_list_item(item, PRODUCT))

    if not list_items:
        ok_dialog(localize(30222), localize(30223))  # No results found
        endOfDirectory(plugin.handle, succeeded=False)
        return

    for list_item in list_items:
        addDirectoryItem(handle=plugin.handle, url=list_item.getPath(), listitem=list_item, isFolder=('/play/' not in list_item.getPath()))

    # More than one page (the API sends 20 at a time and says how many there are).
    meta = content.get('meta') or {}
    if next_url and (meta.get('total') or 0) > page * PAGE_SIZE:
        from xbmcgui import ListItem
        pages = (meta['total'] + PAGE_SIZE - 1) // PAGE_SIZE
        more = ListItem(localize(30055, page=page + 1, pages=pages), offscreen=True)
        more.setArt(dict(icon='DefaultFolder.png', thumb='DefaultFolder.png'))
        addDirectoryItem(handle=plugin.handle, url=next_url, listitem=more, isFolder=True)

    endOfDirectory(plugin.handle)


def generate_list_item(element, element_type, in_my_list=False):
    from xbmcgui import ListItem
    list_item = ListItem(element.get('label') or element.get('title') or '', offscreen=True)
    info_labels = dict(title=element.get('title'))
    uid = element.get('id')
    resources = element.get('resources')
    status = element.get('status') if isinstance(element.get('status'), dict) else {}

    # Lists name a film or show by its page ('page:rrn:content:films:..');
    # the id without 'page:' is the film's stream / the show's seasons.
    base = uid[5:] if (uid or '').startswith('page:') else (uid or '')
    kind = base.split(':')[2] if base.count(':') >= 3 else ''
    menu = []
    entry = element_type == PRODUCT and element.get('type') != 'button'
    if entry and kind == 'films':
        # A film plays on select; its page (trailer, related) is in the context menu.
        list_item.setPath(plugin.url_for(play_uid, uid=base))
        list_item.setProperty('IsPlayable', 'true')
        if element.get('duration'):
            info_labels['duration'] = element.get('duration') / 1000
        menu.append((localize(30053), 'Container.Update(%s)' % plugin.url_for(browse_extras, uid=uid)))
    elif entry and kind == 'shows':
        # A show opens on its episodes (or seasons); related in the context menu.
        list_item.setPath(plugin.url_for(browse_show, uid=base))
        menu.append((localize(30054), 'Container.Update(%s)' % plugin.url_for(browse_extras, uid=uid)))
    elif uid == redbull.WORLD_OF_RED_BULL:
        list_item.setPath(plugin.url_for(iptv_play))         # as in Live TV
        list_item.setProperty('IsPlayable', 'true')
    elif element.get('playable') or element.get('action') == 'play':
        list_item.setPath(plugin.url_for(play_uid, uid=uid))
        list_item.setProperty('IsPlayable', 'true')
        if element.get('duration'):
            info_labels['duration'] = element.get('duration') / 1000
    elif element.get('type') == 'video' and status.get('label') == 'Upcoming':
        # Not streaming yet: selecting it says when it starts. (This branch
        # used to call setPath with three arguments and crash.)
        info_labels['premiered'] = (status.get('start_time') or '')[:10]
        list_item.setPath(plugin.url_for(notify, msg=localize(30024, start=_local_time(status.get('start_time')))))
    elif element_type == COLLECTION:
        list_item.setPath(plugin.url_for(browse_collection, uid=uid))
    elif element_type == PRODUCT:
        list_item.setPath(plugin.url_for(browse_page, uid=uid))

    info_labels['title'] = element.get('label') or element.get('title')
    info_labels['genre'] = element.get('subheading')
    info_labels['plot'] = element.get('long_description') if element.get('long_description') else element.get('short_description')
    # What the API sends beyond the basics: year, age rating, episode info,
    # and an event's status (Live / Upcoming / Replay available ...).
    if element.get('year'):
        info_labels['year'] = element.get('year')
    if element.get('maturity') and element.get('maturity') != 'NR':
        info_labels['mpaa'] = element.get('maturity')
    if element.get('season_number') or element.get('episode_number'):
        info_labels['mediatype'] = 'episode'
        info_labels['season'] = element.get('season_number')
        info_labels['episode'] = element.get('episode_number')
        info_labels['tvshowtitle'] = element.get('show_name')
    label = status.get('label')
    if label in ('Live', 'Upcoming', 'Time TBA'):
        when = '' if label == 'Live' else ' ' + (_local_time(status.get('start_time')) if label == 'Upcoming' else label)
        list_item.setLabel('[COLOR {}]{}{}[/COLOR]  {}'.format('red' if label == 'Live' else 'gray', label.upper()
                                                            if label == 'Live' else 'UPCOMING', when, info_labels['title']))

    if resources:
        # Only the images there are (None upsets Kodi 21: 'Passing None ...').
        art = dict(fanart=redbull.get_image_url(uid, resources, 'landscape'),
                   landscape=redbull.get_image_url(uid, resources, 'landscape'),
                   banner=redbull.get_image_url(uid, resources, 'banner'),
                   poster=redbull.get_image_url(uid, resources, 'poster'),
                   thumb=redbull.get_image_url(uid, resources, 'thumb'))
        list_item.setArt({k: v for k, v in art.items() if v})

    # My List: add or remove, from the context menu, when signed in. Red Bull
    # lists videos, shows, films and events (not collections, channels or athletes).
    if _account() and element_type == PRODUCT \
            and kind not in ('video-channels', 'collections', 'linear-streams', 'person-profiles', '') \
            and element.get('type') != 'button':
        if in_my_list:
            menu.append((localize(30048), 'RunPlugin(%s)' % plugin.url_for(my_list_remove, uid=base)))
        else:
            menu.append((localize(30047), 'RunPlugin(%s)' % plugin.url_for(my_list_add, uid=base)))
    if menu:
        list_item.addContextMenuItems(menu)

    if not list_item.getArt('thumb'):  # Kodi answers '' for no art, never None
        list_item.setArt(dict(thumb=addon_icon()))

    set_video_info(list_item, info_labels)

    return list_item


def _local_time(iso):
    """'2026-12-01T18:00:00.000+00:00' -> local 'Tue 01 Dec 18:00' (or the input)."""
    if not iso:
        return ''
    try:
        from dateutil import parser
        from dateutil.tz import tzlocal
        return parser.parse(iso).astimezone(tzlocal()).strftime('%a %d %b %H:%M')
    except (ValueError, OverflowError, ImportError):
        return iso


def run(params):
    """ Run the routing plugin. Kodi reuses this interpreter between calls
    (reuselanguageinvoker), so what one call learnt about the sign-in is
    forgotten before the next: it re-reads account.json (a sign-in, a
    sign-out or a refresh token rotated by another call). """
    del _SIGNED_IN[:]
    try:
        plugin.handle = int(params[1])           # routing reads it only when it is loaded
    except (IndexError, ValueError):
        plugin.handle = -1
    plugin.run(params)
