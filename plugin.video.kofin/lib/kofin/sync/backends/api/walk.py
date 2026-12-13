"""A library's album directories as an ordered run of rows to list.

Two listings are made of them. The library's music root names every one,
for a walk Kodi makes on its own account. A scan the pass asks for visits
the ones it names and no others, a part at a time (``paths.MUSIC_PART``),
in the same order under the same labels.

A plan can also name a directory for the songs Kodi lacks of it alone
(``MISSING``): the part then lists those songs itself.
"""

from typing import TYPE_CHECKING, Any, Optional
from collections.abc import Iterable

from . import metadata, paths

if TYPE_CHECKING:
    from .store import Store


# A row of a plan that stands for the songs Kodi holds no row for in the
# directory named after it. A music scan removes the songs of the directory
# it scans and files each song it is handed under the path in the song's own
# URL (RemoveSongsFromPath, AddSong), so songs a part lists itself are added
# to their album's directory and cost it nothing. Added by the directory's
# own listing they can cost other songs their rows: that listing has every
# song of the directory removed first, SQLite numbers a new row from the
# highest id left in the table (Kodi 22 declares no AUTOINCREMENT), and each
# id it hands out that a removed song is to have back is one the song is then
# refused.
MISSING = "missing/"


def root_folders(store: "Store", library: str) -> set[str]:
    """Every directory the library's root lists: one with a live song, and
    one that still has songs to shed. A tombstone leaves Kodi only through
    the complete listing of its directory, so a directory whose songs are
    all gone stays listed, empty, until a scan has confirmed it."""
    folders = set(store.folders("Audio", library))
    folders.update(
        placed.parent_id
        for placed in store.tombstones().values()
        if placed.kind == "Audio" and placed.library == library and placed.parent_id
    )
    return folders


def rows(
    store: "Store",
    library: str,
    folders: Optional[Iterable[str]] = None,
    albums: Optional[dict[str, dict[str, Any]]] = None,
) -> list[tuple[str, str]]:
    """(folder, label) in label order, for ``folders`` or for the whole root.

    Kodi walks a listing's folders in label order and numbers albums as it
    adds them, so the label is the album's creation date on the server
    (``metadata.folder_label``). ``albums`` is the library's album payloads
    when the caller already holds them.
    """
    wanted = set(folders) if folders is not None else root_folders(store, library)
    if not wanted:
        return []
    if albums is None:
        albums = {
            item_id: record.item
            for item_id, record in store.records(
                kind="MusicAlbum", library=library
            ).items()
        }
    salts = store.salts()
    return sorted(
        (
            (
                folder,
                metadata.folder_label(albums.get(folder), folder, salts.get(folder, 0)),
            )
            for folder in wanted
        ),
        key=lambda row: (row[1], row[0]),
    )


def missing(
    planned: Iterable[tuple[str, str]], folders: Iterable[str]
) -> list[tuple[str, str]]:
    """The rows of a plan that are of ``folders``, as rows that stand for the
    songs Kodi lacks of each."""
    wanted = set(folders)
    return [(MISSING + folder, label) for folder, label in planned if folder in wanted]


def parts(count: int) -> int:
    """How many parts a plan of ``count`` directories is listed in."""
    return -(-count // paths.MUSIC_PART)
