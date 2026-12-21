"""One-way materialization of Jellyfin playlists as native Kodi playlists.

Each Audio playlist is one ``.m3u8`` under
``special://profile/playlists/music/Kofin/``, named after the playlist's title
(``_unique_stem``, no ``kofin`` prefix). The folder is the ownership boundary —
never touch sibling files under ``playlists/music/``. Video playlists go to
``playlists/video/Kofin/``, beside the per-library smart playlists written at
the end of this module.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import unicodedata
import xml.etree.ElementTree as etree
from typing import (
    Any,
    NamedTuple,
)
from collections.abc import Iterable

import xbmcvfs

from kofin.core import settings
from kofin.core.http import HttpError
from kofin.core.log import Logger
from kofin.core.api import paged
from kofin.sync import kofindb as jellyfin_db
from kofin.sync.policy import reference_checksum
from kofin.sync.nodes import fs, video

LOG = Logger(__name__)

FOLDER_NAME = "Kofin"
PLAYLISTS_MUSIC = "special://profile/playlists/music"
PAGE_SIZE = 100

# How a managed playlist folder gets the addon's own icon instead of Kodi's
# generic folder glyph. Kodi looks only for the names in its folder-art lists
# (advancedsettings ``<musicthumbs>`` and the video equivalent), which hold
# ``folder.jpg`` and not ``folder.png``. It picks the decoder off the bytes,
# so the addon's PNG goes in under the .jpg name and keeps its alpha. The file
# is a copy of the node tree's icon (video.NODE_ROOT_ICON). A folder Kodi has
# already listed shows the icon only on a cold listing.
FOLDER_ICON = "folder.jpg"
FOLDER_ICON_SOURCE = "kofin-node.png"

# A Downloaded-music smart playlist an earlier version wrote; removed when
# the .m3u8 is written (write_downloaded_music_list).
DOWNLOADED_MUSIC_XSP = "Downloaded music.xsp"

# The Downloaded-music view, as a plain playlist of the downloaded songs: their
# rows keep their plugin URLs, so a path rule on the downloads folder matches
# nothing (write_downloaded_music_list). Exempt from the prune like the .xsp, and
# its stem is reserved, so a server playlist of that title takes "(2)" rather
# than the two writing over each other.
DOWNLOADED_MUSIC_M3U8 = "Downloaded music.m3u8"
RESERVED_STEMS = frozenset({os.path.splitext(DOWNLOADED_MUSIC_M3U8)[0].lower()})
OURS = frozenset({DOWNLOADED_MUSIC_XSP, DOWNLOADED_MUSIC_M3U8})


VIDEO_VIEW_TYPES = frozenset({"movies", "tvshows", "musicvideos"})
AUDIO_ITEM_TYPES = frozenset({"Audio"})
VIDEO_ITEM_TYPES = frozenset(
    {"Movie", "Episode", "MusicVideo", "Video", "Trailer", "TvChannel"}
)
VIDEO_MEDIA_TYPES = frozenset({"movie", "episode", "musicvideo"})


# A stop for a server that over-reports ``TotalRecordCount`` and re-emits
# earlier rows on later pages. Paging ends on a short page, so this only bites
# when full pages keep coming; a playlist longer than this is not real.
MAX_PLAYLIST_ITEMS = 20000

# Characters the filesystem or playlist path cannot carry. Keep the server
# name otherwise intact (Unicode allowed).
_UNSAFE = re.compile(r'[/\\<>:"|?*\x00-\x1f]')

# A file name has at most 255 bytes. A playlist's is its stem, " (n)" while
# another playlist has the same title, and ".m3u8.tmp" while it is written.
MAX_STEM_BYTES = 255 - len(" (9999)") - len(".m3u8.tmp")


class Entry(NamedTuple):
    """One playlist line, with what Kodi needs to render it before playback.

    ``path`` is the line the resolver gives; the rest fills the ``#EXTINF``
    header so the file reads correctly on its own (Kodi replaces the label
    from the song row once the list resolves, but a playlist that has to state
    a duration — "Total duration" before anything is queued — has one).
    """

    path: str
    title: str
    artist: str = ""
    track: int = 0
    duration: int = 0


def managed_dir(root: str | None = None) -> str:
    """Absolute path to the managed playlist folder."""
    if root is not None:
        return root
    base = xbmcvfs.translatePath(PLAYLISTS_MUSIC)
    return os.path.join(base, FOLDER_NAME)


def _icon_source() -> str:
    """Absolute path to the shipped icon, or '' when the addon path is unknown.

    Same defensive posture as ``browse._addon_media``: a missing icon costs a
    folder glyph, and must never cost a playlist refresh.
    """
    try:
        path = settings.addon_path()
    except Exception:  # pragma: no cover - defensive
        return ""
    if not path:
        return ""
    return os.path.join(path, "resources", "media", FOLDER_ICON_SOURCE)


def write_folder_icon(directory: str) -> bool:
    """Put :data:`FOLDER_ICON` in a managed folder. True when it was written.

    Skipped when the file is already the right size, because this runs on the
    playlist poll: rewriting it every pass would churn the folder's mtime for
    nothing (see :func:`_write_text`). Size is the cheap proxy for "the same
    icon" — the only way it changes is a new addon version shipping a new one.
    """
    source = _icon_source()
    if not source or not os.path.isfile(source):
        return False
    target = os.path.join(directory, FOLDER_ICON)
    try:
        if os.path.isfile(target) and os.path.getsize(target) == os.path.getsize(
            source
        ):
            return False
        shutil.copyfile(source, target)
    except OSError:
        LOG.exception("failed to write the playlist folder icon to %s", directory)
        return False
    return True


def write_downloaded_music_list(
    entries: Iterable[Entry], root: str | None = None
) -> bool:
    """The Downloaded-music view as a plain playlist of ``entries``. The
    smart playlist goes when this is written; True if the file was written."""
    directory = managed_dir(root)
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        LOG.exception("cannot create the managed playlist folder %s", directory)
        return False
    write_folder_icon(directory)
    stale = os.path.join(directory, DOWNLOADED_MUSIC_XSP)
    if os.path.exists(stale):
        try:
            os.remove(stale)
        except OSError:
            LOG.exception("failed to remove %s", stale)
    return _write_text(
        os.path.join(directory, DOWNLOADED_MUSIC_M3U8), render_m3u8(entries)
    )


def safe_filename(name: str) -> str:
    """File stem from a Jellyfin playlist name (extension added by caller).

    A name the filesystem encoding cannot carry folds to ASCII, as a
    download's does (``downloads/files.sanitize``), before the unsafe
    characters go: the fold makes some of them (``／`` is ``/``).
    """
    cleaned = (name or "").strip()
    try:
        cleaned.encode(sys.getfilesystemencoding() or "utf-8")
    except UnicodeEncodeError:
        cleaned = (
            unicodedata.normalize("NFKD", cleaned)
            .encode("ascii", "ignore")
            .decode("ascii")
            .strip()
        )
    return _UNSAFE.sub("_", cleaned).rstrip(" .") or "playlist"


def _cut(stem: str) -> str:
    """``stem`` cut to MAX_STEM_BYTES where a character ends."""
    cut = stem.encode("utf-8")[:MAX_STEM_BYTES].decode("utf-8", "ignore")
    return cut.rstrip(" .") or "playlist"


def entry_label(entry: Entry) -> str:
    """The ``#EXTINF`` label Kodi writes for a library song: ``NN. Artist - Title``."""
    label = entry.title or ""
    if entry.artist:
        label = "%s - %s" % (entry.artist, label) if label else entry.artist
    if entry.track:
        label = "%02d. %s" % (entry.track, label) if label else "%02d." % entry.track
    return label


def render_m3u8(entries: Iterable[Entry]) -> str:
    """Build extended m3u8 text."""
    lines = ["#EXTM3U"]
    for entry in entries:
        label = entry_label(entry).replace("\n", " ").replace("\r", "")
        lines.append("#EXTINF:%d,%s" % (entry.duration or -1, label))
        lines.append(entry.path)
    lines.append("")
    return "\n".join(lines)


def _stem(filename: str) -> str:
    """The key ``taken`` holds a file name under."""
    return os.path.splitext(filename)[0].lower()


def _unique_stem(name: str, taken: set[str]) -> str:
    base = _cut(safe_filename(name))
    candidate = base
    n = 2
    while candidate.lower() in taken:
        candidate = "%s (%d)" % (base, n)
        n += 1
    taken.add(candidate.lower())
    return candidate


def _stem_matches_title(name: str, filename: str) -> bool:
    """True when ``filename`` is this title, or its ``Title (n)``
    disambiguation, with the title cut as :func:`_unique_stem` cuts it or
    whole: the cut leaves room for a number, and a stored name past it is
    one the filesystem took.

    A membership rewrite keeps that file: recomputing the stem would turn
    ``Title (2).m3u8`` into ``Title.m3u8`` over whoever owns the base name.
    """
    stem = os.path.splitext(filename)[0]
    whole = safe_filename(name)
    return _is_title_stem(stem, whole) or _is_title_stem(stem, _cut(whole))


def _is_title_stem(stem: str, base: str) -> bool:
    if stem == base:
        return True
    prefix = base + " ("
    if not (stem.startswith(prefix) and stem.endswith(")")):
        return False
    number = stem[len(prefix) : -1]
    return number.isdigit() and int(number) >= 2


def assign_playlist_filename(
    name: str, taken: set[str], stored_filename: str | None = None
) -> str:
    """The .m3u8 name to write. Reuses ``stored_filename`` while the title matches.

    ``taken`` holds other names' collisions only; this playlist's stored stem
    must not be in it, or every rewrite mints ``Name (2).m3u8``.
    """
    if stored_filename and _stem_matches_title(name, stored_filename):
        stem = os.path.splitext(stored_filename)[0]
        if stem.lower() not in taken:
            taken.add(stem.lower())
            return stored_filename
    return _unique_stem(name, taken) + ".m3u8"


def _m3u8_stems(directory: str, keep: str | None = None) -> set[str]:
    """Stems already on disk that :func:`_unique_stem` must not reuse.

    ``keep`` is this playlist's current filename, not a collision.
    """
    taken: set[str] = set(RESERVED_STEMS)
    for name in _list_files(directory):
        if not name.endswith(".m3u8"):
            continue
        if keep and name == keep:
            continue
        taken.add(os.path.splitext(name)[0].lower())
    return taken


def enabled_kinds(views: Iterable[Any], whitelist: set[str]) -> set[str]:
    """Audio/Video sides that should materialize, from synced library kinds."""
    kinds: set[str] = set()
    for view in views:
        view_id = getattr(view, "view_id", None) or (
            view.get("Id") if isinstance(view, dict) else None
        )
        media = getattr(view, "media_type", None) or (
            view.get("media_type") if isinstance(view, dict) else None
        )
        if not view_id or view_id not in whitelist:
            continue
        if media == "music":
            kinds.add("Audio")
        elif media in VIDEO_VIEW_TYPES:
            kinds.add("Video")
    return kinds


def playlist_side(media_type: str, items: Iterable[dict[str, Any]]) -> str | None:
    """Audio or Video when the playlist is homogeneous; None to skip (mixed/empty type)."""
    declared = media_type or ""
    if declared not in ("Audio", "Video"):
        return None
    seen: set[str] = set()
    for item in items:
        item_type = item.get("Type") or ""
        if not item_type:
            continue
        if item_type in AUDIO_ITEM_TYPES:
            seen.add("Audio")
        elif item_type in VIDEO_ITEM_TYPES:
            seen.add("Video")
        else:
            seen.add(item_type)
        if len(seen) > 1:
            return None
    if seen and declared not in seen:
        return None
    return declared


def _iter_playlist_items(api: Any, playlist_id: str) -> list[dict[str, Any]]:
    """Every entry of the playlist, in its order: an entry may repeat an item,
    so nothing is deduplicated."""
    return list(
        paged(
            lambda start, limit: api.playlist_items(
                playlist_id, start_index=start, limit=limit
            ),
            PAGE_SIZE,
            dedupe=False,
            cap=MAX_PLAYLIST_ITEMS,
            what="playlist %s" % playlist_id,
        )
    )


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def _write_text(path: str, content: str) -> bool:
    """Write the file unless it already says this. True when it was written.

    A playlist nobody edited must not churn its mtime — skins sort playlist
    folders by date, and a rewrite invalidates Kodi's directory cache.
    """
    if _read_text(path) == content:
        return False

    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory)
    # Atomic-ish: write temp then replace so a crash mid-write leaves the old file.
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    os.replace(tmp, path)
    return True


def _list_files(directory: str) -> list[str]:
    if not os.path.isdir(directory):
        return []
    return [
        name
        for name in os.listdir(directory)
        if os.path.isfile(os.path.join(directory, name))
    ]


def cleanup_managed_playlists(root: str | None = None) -> int:
    """Remove the managed ``Kofin/`` folder (or empty it). Returns files removed.

    The Downloaded-music view survives the sweep (with the folder icon, which
    exists for whatever remains): this cleanup is "stop mirroring the server's
    playlists", and the downloads view mirrors nothing — turning playlist sync
    off must not take the offline library's music view with it.
    """
    directory = managed_dir(root)
    if not os.path.isdir(directory):
        return 0
    names = _list_files(directory)
    keep = {name for name in names if name in OURS}
    if keep:
        keep.add(FOLDER_ICON)
    removed = 0
    for name in names:
        if name in keep:
            continue
        try:
            os.remove(os.path.join(directory, name))
            removed += 1
        except OSError:
            LOG.exception("failed to remove managed playlist %s", name)
    try:
        if not os.listdir(directory):
            os.rmdir(directory)
    except OSError:
        pass
    LOG.debug("music playlists: cleaned %d managed file(s)", removed)
    return removed


def _audio_ids(items: Iterable[dict[str, Any]]) -> list[str]:
    """Keep server order and duplicates; a playlist may repeat one track."""
    return [
        str(item["Id"])
        for item in items
        if item.get("Id") and (not item.get("Type") or item.get("Type") == "Audio")
    ]


def _entries_for(
    items: list[dict[str, Any]],
    side: str,
    resolver: Any = None,
) -> tuple[list[Entry], int]:
    """The lines of one playlist, in the server's order, duplicates kept.

    The ``resolver`` (``entry(item, side) -> Entry | None``) answers for each
    item the pass has filed (backends/api/playlists.py); an item it has not,
    or an item with no id, is counted missing.
    """
    entries: list[Entry] = []
    missing = 0
    for item in items:
        if not item.get("Id") or resolver is None:
            missing += 1
            continue
        entry = resolver.entry(item, side)
        if entry is None:
            missing += 1
            continue
        entries.append(entry)
    return entries, missing


def write_playlist_file(
    directory: str,
    name: str,
    entries: Iterable[Entry],
    taken: set[str],
    stored_filename: str | None = None,
) -> tuple[str, bool]:
    """Write one .m3u8. Returns (filename, written); ValueError for a name
    that is no entry of ``directory``."""
    filename = assign_playlist_filename(name, taken, stored_filename)
    path = fs.entry(directory, filename)
    return filename, _write_text(path, render_m3u8(entries))


def remove_managed_file(directory: str, filename: str) -> bool:
    path = os.path.join(directory, filename)
    if not filename or not os.path.isfile(path):
        return False
    try:
        os.remove(path)
        return True
    except OSError:
        LOG.exception("failed to remove managed playlist %s", filename)
        return False


def _reserved(side: str, filename: str) -> bool:
    """A music playlist file under a generated view's name (RESERVED_STEMS).
    Only a server playlist stored there before the stem was reserved has one,
    and it is moved off it on its next pass even while its Etag holds."""
    return (
        side == "Audio"
        and bool(filename)
        and os.path.splitext(filename)[0].lower() in RESERVED_STEMS
    )


def _remove_stored(
    directory: str, side: str, filename: str, copy: str | None = None
) -> bool:
    """Remove a server playlist's stored file. A reserved name is the view's,
    which the download list writes over it, so it stands unless
    it still holds exactly ``copy``, the playlist's file under its new name:
    then no view was written there and the file is the playlist's alone."""
    if _reserved(side, filename):
        if copy is None or _read_text(os.path.join(directory, filename)) != (
            _read_text(os.path.join(directory, copy))
        ):
            return False
    return remove_managed_file(directory, filename)


class Materialized(NamedTuple):
    """What writing one playlist's file came to."""

    filename: str
    written: bool  # the file on disk changed
    renamed: bool  # written under a name other than the stored one
    entries: int
    missing: int


def _checksum(playlist: dict[str, Any]) -> str:
    etag = playlist.get("Etag") or ""
    return (reference_checksum(etag) or "") if etag else ""


def _on_disk(directory: str, filename: str) -> bool:
    return bool(filename) and os.path.isfile(os.path.join(directory, filename))


def _stands(stored: Any, side: str, checksum: str, directory: str) -> bool:
    """Whether the stored copy is current: the same side, a filename on disk,
    the Etag's checksum, and not a reserved name. An empty checksum never
    stands: it is the mark of a short write, and of a playlist the server
    gave no Etag. A file the state names but disk no longer holds never
    stands either — the Etag does not move when the file is lost, so without
    this a playlist another writer deleted from the folder (a title starting
    with "kofin" once was) would never be written again."""
    return bool(
        stored
        and stored[0] == side
        and stored[1]
        and checksum
        and stored[2] == checksum
        and not _reserved(side, stored[1])
        and _on_disk(directory, stored[1])
    )


def _materialize(
    state: jellyfin_db.JellyfinDatabase,
    playlist: dict[str, Any],
    items: list[dict[str, Any]],
    side: str,
    stored: Any,
    directory: str,
    taken: set[str],
    resolver: Any,
) -> Materialized:
    """Write the playlist's file, keeping its stored name while the title
    matches, and record the state. A stored file under another name is the
    caller's to remove: within a pass, another playlist may hold that name.

    A write the resolver left short (an entry the pass has not filed yet)
    stays dirty: the server's Etag will not move when Kodi files the item,
    so the checksum is withheld and the next pass resolves again.
    """
    entries, missing = _entries_for(items, side, resolver)
    keep = stored[1] if stored and stored[0] == side else None
    filename, written = write_playlist_file(
        directory,
        playlist.get("Name") or "playlist",
        entries,
        taken,
        stored_filename=keep,
    )
    renamed = bool(stored and stored[1] != filename)
    state.add_playlist_state(
        playlist.get("Id") or "",
        side,
        filename,
        "" if resolver is not None and missing else _checksum(playlist),
    )
    if missing:
        LOG.debug(
            "playlist %s: %d item(s), %d not in the Kodi library",
            playlist.get("Name"),
            len(entries),
            missing,
        )
    return Materialized(filename, written, renamed, len(entries), missing)


def _directory(side: str, music_root: str | None, video_root: str | None) -> str:
    if side == "Audio":
        return managed_dir(music_root)
    return video_root if video_root is not None else managed_video_dir()


def _drop(
    state: jellyfin_db.JellyfinDatabase,
    playlist_id: str,
    stored: Any,
    music_root: str | None,
    video_root: str | None,
) -> bool:
    """Remove a stored playlist's file and its state. True when there was one."""
    if not stored:
        return False
    _remove_stored(_directory(stored[0], music_root, video_root), stored[0], stored[1])
    state.remove_playlist_state(playlist_id)
    return True


def forget(
    state: jellyfin_db.JellyfinDatabase,
    playlist_id: str,
    music_root: str | None = None,
    video_root: str | None = None,
) -> bool:
    """Remove the file and the state of a playlist the server says is gone.
    True when there was one."""
    stored = state.get_playlist_state(playlist_id)
    return _drop(state, playlist_id, stored, music_root, video_root)


def _gone(api: Any, playlist_id: str) -> bool:
    """Whether the server says the playlist is gone. Jellyfin answers 404
    for a playlist deleted and for one the user can no longer see; any
    other answer, a failure included, keeps it."""
    try:
        api.item(playlist_id)
    except HttpError as error:
        return error.status == 404
    except Exception as error:
        LOG.debug("playlist %s not confirmed gone: %s", playlist_id, error)
    return False


def apply_one(
    api: Any,
    state: jellyfin_db.JellyfinDatabase,
    playlist: dict[str, Any],
    kinds: set[str],
    music_root: str | None = None,
    video_root: str | None = None,
    resolver: Any = None,
) -> bool:
    """Materialize one server playlist. True when a file was written or removed.

    A stored copy whose Etag still holds is current without a read of the
    playlist's items: the server's Etag moves with every save of the
    playlist, and the side a copy is written on is the one it declares.
    """
    playlist_id = playlist.get("Id") or ""
    if not playlist_id:
        return False
    stored = state.get_playlist_state(playlist_id)
    declared = playlist.get("MediaType") or ""
    if declared in kinds and _stands(
        stored,
        declared,
        _checksum(playlist),
        _directory(declared, music_root, video_root),
    ):
        return False
    items = _iter_playlist_items(api, playlist_id)
    side = playlist_side(declared, items)
    if side is None or side not in kinds:
        return _drop(state, playlist_id, stored, music_root, video_root)
    directory = _directory(side, music_root, video_root)
    if not os.path.isdir(directory):
        os.makedirs(directory)
    write_folder_icon(directory)
    keep = stored[1] if stored and stored[0] == side else None
    taken = _m3u8_stems(directory, keep=keep)
    done = _materialize(
        state, playlist, items, side, stored, directory, taken, resolver
    )
    if done.renamed and stored is not None:
        _remove_stored(directory, stored[0], stored[1], copy=done.filename)
    return done.written or done.renamed


def reconcile(
    api: Any,
    state: jellyfin_db.JellyfinDatabase,
    kinds: set[str],
    music_root: str | None = None,
    video_root: str | None = None,
    resolver: Any = None,
    listed: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Every playlist of the enabled sides written from the server's listing
    (``listed``, or the server is asked), those whose Etag still holds
    skipped unread, and a stored one the listing leaves out removed once
    the server says it is gone."""
    stats = {"playlists": 0, "written": 0, "tracks": 0, "skipped": 0, "pruned": 0}
    if not kinds:
        return stats
    if listed is None:
        listed = api.playlists()

    directories = {
        kind: _directory(kind, music_root, video_root) for kind in ("Audio", "Video")
    }
    for kind in kinds:
        if not os.path.isdir(directories[kind]):
            os.makedirs(directories[kind])
            write_folder_icon(directories[kind])
    # Each side's file names the pass holds, and the playlist holding each.
    want: dict[str, dict[str, str]] = {"Audio": {}, "Video": {}}
    taken: dict[str, set[str]] = {"Audio": set(RESERVED_STEMS), "Video": set()}

    def keep(playlist_id: str, prior: Any) -> None:
        """A playlist the pass could not write keeps its file, its state and
        its name, unless another playlist of the pass has written the file."""
        if prior and prior[0] in want:
            want[prior[0]].setdefault(prior[1], playlist_id)
            taken[prior[0]].add(_stem(prior[1]))

    listed_ids: set[str] = set()
    pending: list[tuple[dict[str, Any], Any]] = []
    for playlist in listed:
        playlist_id = playlist.get("Id") or ""
        if not playlist_id:
            continue
        listed_ids.add(playlist_id)
        declared = playlist.get("MediaType") or ""
        if declared not in kinds:
            continue
        stored = state.get_playlist_state(playlist_id)
        if stored is not None and _stands(
            stored, declared, _checksum(playlist), directories[declared]
        ):
            want[declared][stored[1]] = playlist_id
            taken[declared].add(_stem(stored[1]))
            stats["playlists"] += 1
        else:
            pending.append((playlist, stored))
    claims = _claim_kept_names(pending, taken)
    # A playlist Kodi has is named before a new one, so a name one of them
    # gives up, or keeps through a failed read, is settled first.
    pending.sort(key=lambda entry: not entry[1])

    moved: list[tuple[Any, str]] = []
    for playlist, stored in pending:
        playlist_id = playlist["Id"]
        try:
            items = _iter_playlist_items(api, playlist_id)
        except Exception:
            LOG.exception(
                "playlist %s: items listing failed; keeping prior state", playlist_id
            )
            keep(playlist_id, stored)
            continue
        side = playlist_side(playlist.get("MediaType") or "", items)
        claim = claims.get(playlist_id)
        if claim is not None:
            # Its own name, back for its write, or for another playlist
            # when it is no longer a playlist of its side.
            taken[claim[0]].discard(claim[1])
        if side is None:
            continue
        try:
            done = _materialize(
                state,
                playlist,
                items,
                side,
                stored,
                directories[side],
                taken[side],
                resolver,
            )
        except Exception:
            LOG.exception("playlist %s: not written; keeping prior state", playlist_id)
            keep(playlist_id, stored)
            continue
        stats["tracks"] += done.entries
        stats["skipped"] += done.missing
        if done.renamed:
            moved.append((stored, done.filename))
        want[side][done.filename] = playlist_id
        stats["playlists"] += 1
        if done.written:
            stats["written"] += 1

    for stored, filename in moved:
        # The name a renamed playlist left may be another's by now.
        left = stored[0]
        if (
            left in want
            and stored[1] not in want[left]
            and _remove_stored(directories[left], left, stored[1], copy=filename)
        ):
            stats["pruned"] += 1
    _prune(api, state, kinds, directories, want, listed_ids, stats)
    LOG.debug(
        "playlists: %d playlist(s), %d rewritten, %d track(s), "
        "%d skipped, %d pruned",
        stats["playlists"],
        stats["written"],
        stats["tracks"],
        stats["skipped"],
        stats["pruned"],
    )
    return stats


def _claim_kept_names(
    pending: list[tuple[dict[str, Any], Any]], taken: dict[str, set[str]]
) -> dict[str, tuple[str, str]]:
    """Claim in ``taken`` the name each pending playlist keeps (its title
    still matches its stored file) before any playlist is named, so neither
    a new playlist nor a renamed one named first takes it. Returns each
    claim, side and key, by playlist id: a playlist gives its own back
    before it is written, since ``taken`` holds other names' collisions."""
    claims: dict[str, tuple[str, str]] = {}
    for playlist, stored in pending:
        if not (stored and stored[1]) or not _stem_matches_title(
            playlist.get("Name") or "playlist", stored[1]
        ):
            continue
        side = playlist.get("MediaType") or ""
        stem = _stem(stored[1])
        if stem not in taken[side]:
            taken[side].add(stem)
            claims[playlist["Id"]] = (side, stem)
    return claims


def _prune(
    api: Any,
    state: jellyfin_db.JellyfinDatabase,
    kinds: set[str],
    directories: dict[str, str],
    want: dict[str, dict[str, str]],
    listed_ids: set[str],
    stats: dict[str, int],
) -> None:
    """Remove the stored states of the enabled sides the pass did not write,
    then every managed file it did not write. A state whose file another
    playlist of the pass holds goes, and the file stays. A state the
    listing named is no longer a playlist of its side; one the listing left
    out goes only when the server says it is gone, since a listing proves
    nothing by what it leaves out."""
    for playlist_id, media_type, filename, _checksum in state.get_playlist_states():
        if media_type not in kinds:
            continue
        holder = want[media_type].get(filename)
        if holder == playlist_id:
            continue
        if holder is not None:
            state.remove_playlist_state(playlist_id)
            continue
        if playlist_id not in listed_ids and not _gone(api, playlist_id):
            want[media_type][filename] = playlist_id
            continue
        _remove_stored(directories[media_type], media_type, filename)
        state.remove_playlist_state(playlist_id)
        stats["pruned"] += 1

    audio_dir, video_dir = directories["Audio"], directories["Video"]
    want_audio, want_video = want["Audio"], want["Video"]
    if "Audio" in kinds:
        for existing in _list_files(audio_dir):
            if existing.endswith(".tmp"):
                # A view's is spared: the download workers write the views,
                # and one may have its temporary file open now.
                if existing[: -len(".tmp")] not in OURS:
                    try:
                        os.remove(os.path.join(audio_dir, existing))
                    except OSError:
                        pass
                continue
            if existing == FOLDER_ICON or existing in OURS:
                continue
            if existing.endswith(".m3u8") and existing not in want_audio:
                try:
                    os.remove(os.path.join(audio_dir, existing))
                    stats["pruned"] += 1
                except OSError:
                    LOG.exception("failed to prune managed playlist %s", existing)
    if "Video" in kinds:
        for existing in _list_files(video_dir):
            if existing.endswith(".m3u8") and existing not in want_video:
                try:
                    os.remove(os.path.join(video_dir, existing))
                    stats["pruned"] += 1
                except OSError:
                    LOG.exception("failed to prune managed playlist %s", existing)


def cleanup_video_playlists(root: str | None = None) -> int:
    """Remove managed Jellyfin video .m3u8 files from the video Kofin folder.

    Library smart playlists (.xsp) and the folder icon stay.
    """
    directory = root if root is not None else managed_video_dir()
    if not os.path.isdir(directory):
        return 0
    removed = 0
    for name in _list_files(directory):
        if not name.endswith(".m3u8"):
            continue
        try:
            os.remove(os.path.join(directory, name))
            removed += 1
        except OSError:
            LOG.exception("failed to remove managed video playlist %s", name)
    return removed


def parse_m3u_paths(text: str) -> list[str]:
    """Ordered file lines from an extended m3u, comments skipped."""
    paths: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        paths.append(line)
    return paths


# --- the video smart playlists -------------------------------------------------
#
# One .xsp per synced video library, in a managed folder under Kodi's own
# video playlists, written whole every pass. Only the folder icon can carry
# the addon's art (a .tbn beside an .xsp does nothing). Ownership differs from
# the music side above: here the ``kofin`` prefix gates every .xsp deletion,
# and a foreign file other than an ``.m3u8`` is spared.

PLAYLIST_KINDS = ("movies", "tvshows", "musicvideos")


def video_playlists_dir() -> str:
    """Kodi's own video playlist directory -- the user's, not ours."""
    return xbmcvfs.translatePath("special://profile/playlists/video")


def managed_video_dir() -> str:
    """The managed folder inside it -- ours."""
    return os.path.join(video_playlists_dir(), FOLDER_NAME)


def video_playlist_file(view: dict[str, Any]) -> str:
    return "%s%s%s.xsp" % (fs.PREFIX, view["Media"], view["Id"])


def build_video_playlist(view: dict[str, Any], mixed: bool = False) -> etree.Element:
    xml = etree.Element("smartplaylist", {"type": view["Media"]})
    etree.SubElement(xml, "name").text = (
        view["Name"] if not mixed else "%s (%s)" % (view["Name"], view["Media"])
    )
    etree.SubElement(xml, "match").text = "all"
    video.path_rule(xml, view["Path"])
    return xml


def write_video_playlists(entries: Iterable[Any]) -> None:
    """One playlist per video-kind entry; the folder, its icon, and a
    reconcile of whatever else kofin left in there."""
    directory = managed_video_dir()

    if not os.path.isdir(directory):
        os.makedirs(directory)

    write_folder_icon(directory)
    keep = set()

    for view, mixed in entries:
        if view["Media"] not in PLAYLIST_KINDS:
            continue
        name = video_playlist_file(view)
        etree.ElementTree(build_video_playlist(view, mixed)).write(
            fs.entry(directory, name)
        )
        keep.add(name)

    # The ``.m3u8`` files in this folder are the Jellyfin video playlists,
    # owned by the materializer (reconcile/_prune) — not ours to prune here,
    # even one whose title starts with "kofin" and so carries the deletion
    # prefix. Only the smart playlists (.xsp) are this writer's.
    keep.update(name for name in fs.listdir(directory)[1] if name.endswith(".m3u8"))

    for name in fs.remove_managed_entries(directory, keep=keep, label="playlist"):
        LOG.debug("--[ playlists ] pruned stale %s", name)


def remove_video_playlists() -> None:
    """Remove every generated playlist, the managed folder with them.

    The generated files and the folder's own icon go, the folder once it is
    empty; anything else in there is not ours to remove.
    """
    directory = managed_video_dir()
    fs.remove_managed_entries(directory, also=(FOLDER_ICON,), label="playlist")
    fs.remove_empty(directory)
