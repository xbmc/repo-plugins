# Module: default
# Author: jurialmunkey
# License: GPL v.3 https://www.gnu.org/copyleft/gpl.html
from tmdbhelper.lib.script.method.decorators import is_in_kwargs, get_tmdb_id
from tmdbhelper.lib.addon.plugin import get_localized


def get_tmdb_authenticator():
    from tmdbhelper.lib.api.tmdb.api import TMDb
    from tmdbhelper.lib.api.tmdb.users import TMDbUser
    return TMDbUser(api_key=TMDb.api_key).authenticator


def reopen_tmdb_settings():
    from tmdbhelper.lib.addon.plugin import get_setting
    from tmdbhelper.lib.addon.settings import AddonSettingsDialog
    label = 32169 if get_setting('tmdb_user_token', 'str') else 32010
    AddonSettingsDialog(32017, label).reopen()


def authenticate_tmdb(return_settings=False, **kwargs):
    try:
        return get_tmdb_authenticator().authorised_access
    finally:
        if return_settings:
            reopen_tmdb_settings()


def revoke_tmdb(return_settings=False, **kwargs):
    try:
        return get_tmdb_authenticator().revoke_login()
    finally:
        if return_settings:
            reopen_tmdb_settings()


@is_in_kwargs({'tmdb_type': ['movie', 'tv']})
@get_tmdb_id
def sync_tmdb(tmdb_type=None, tmdb_id=None, season=None, episode=None, sync_type=None, **kwargs):
    """Compatibility entry point for TMDb actions in Sync Options."""
    from tmdbhelper.lib.script.sync.menu_default import sync_item
    sync_type = {
        'favorite': 'tmdbfavorites', 'userlist': 'tmdbuserlist', 'rating': 'tmdbrating',
    }.get(sync_type, sync_type)
    sync_item(tmdb_type=tmdb_type, tmdb_id=tmdb_id, season=season, episode=episode, sync_type=sync_type)


def refresh_item(tmdb_type, tmdb_id, season=None, episode=None, **kwargs):
    import xbmcgui
    from tmdbhelper.lib.addon.dialog import BusyDialog
    from tmdbhelper.lib.script.method.kodi_utils import container_refresh
    from tmdbhelper.lib.addon.plugin import get_localized, convert_type
    from tmdbhelper.lib.items.database.baseitem_factories.factory import BaseItemFactory

    def refresh_item_factory(season=None, episode=None):
        mediatype = convert_type(tmdb_type, 'dbtype', season, episode)
        sync = BaseItemFactory(mediatype)
        sync.tmdb_id = tmdb_id
        sync.season = season
        sync.episode = episode
        sync.cache_refresh = 'force'
        sync.cache_translations = True
        sync.clear_user_art = True
        sync.data

    with BusyDialog():
        refresh_item_factory(season, episode)

        if episode is not None:
            refresh_item_factory(season)

        if season is not None:
            refresh_item_factory()

    xbmcgui.Dialog().ok(get_localized(32233), f'{tmdb_type} {tmdb_id} {season if season else ""} {episode if episode else ""}')
    container_refresh()


def delete_itemtype(mediatype=None, confirmation=True, **kwargs):
    from xbmcgui import Dialog
    from tmdbhelper.lib.addon.dialog import ProgressDialog
    from tmdbhelper.lib.addon.logger import TimerFunc
    from tmdbhelper.lib.items.database.database import ItemDetailsDatabase

    routes = {
        'movie': {
            'label': get_localized(342),
            'baseitems': ('movie', 'collection', ),
            'tables': (),
        },
        'tvshow': {
            'label': get_localized(20343),
            'baseitems': ('tvshow', 'season', 'episode', ),
            'tables': (),
        },
        'all': {
            'label': get_localized(593),
            'baseitems': ('person', 'tvshow', 'season', 'episode', 'movie', 'collection', ),
            'tables': ('user_art', ),
        },
    }

    if not mediatype:
        choices = [i for i in routes.keys()]
        x = Dialog().select(get_localized(32773), [routes[i]['label'] for i in choices])
        if x == -1:
            return
        mediatype = choices[x]

    if mediatype not in routes:
        raise Exception(f'The mediatype {mediatype} is not valid!')

    if not Dialog().yesno(
        (
            f'{get_localized(32387).format(mediatype.capitalize())}: '
            f'{get_localized(19194)}'
        ),
        (
            f'[B][COLOR=red][UPPERCASE]{get_localized(14117)}[/UPPERCASE][/COLOR][/B] - '
            f'{get_localized(32053)}'
        )
    ):
        return

    with ProgressDialog(
        title=f'{get_localized(32387).format(mediatype.capitalize())}',
        total=(len(routes[mediatype]['baseitems']) + len(routes[mediatype]['tables']) + 1),
        background=False,
    ) as progress_dialog:
        database = ItemDetailsDatabase()
        with TimerFunc(f'Deleting mediatype {mediatype}:', inline=True), database.session():
            for i in routes[mediatype]['baseitems']:
                statement = f'DELETE FROM baseitem WHERE mediatype="{i}"'
                progress_dialog.update(statement)
                database.del_list_values(
                    table='user_art',
                    values=(i, ),
                    conditions='parent_id IN (SELECT id FROM baseitem WHERE mediatype=?)',
                )
                database.execute_sql(statement)
            for i in routes[mediatype]['tables']:
                statement = f'DELETE FROM {i}'
                progress_dialog.update(statement)
                database.execute_sql(statement)
            progress_dialog.update('Vacuuming database...')
            database.vacuum()

    # Deleted rows can feed other items' assembled metadata, such as a person's appearances.
    from tmdbhelper.lib.items.database.details.client import DetailsClient
    DetailsClient().invalidate()

    if confirmation:
        head = get_localized(32387).format(mediatype.capitalize())
        data = get_localized(32051).format(mediatype)
        Dialog().ok(head, data)


def delete_listdata(patterns=(), **kwargs):
    from tmdbhelper.lib.addon.dialog import ProgressDialog
    from tmdbhelper.lib.addon.logger import TimerFunc
    from tmdbhelper.lib.files.bcache import BasicCache

    with ProgressDialog(
        title=f'{get_localized(32387).format("List")}',
        total=len(patterns) + 1 if patterns else 2,
        background=False,
    ) as progress_dialog:
        database = BasicCache(filename='ItemContainer.db').ret_cache()
        with TimerFunc(f'Deleting list data:', inline=True), database.session():
            for pattern in patterns:
                statement = f'DELETE FROM simplecache WHERE id LIKE "{pattern}"'
                progress_dialog.update(statement)
                database.execute_sql(statement)
            if not patterns:
                statement = f'DELETE FROM simplecache'
                progress_dialog.update(statement)
                database.execute_sql(statement)
            progress_dialog.update('Vacuuming database...')
            database.vacuum()
