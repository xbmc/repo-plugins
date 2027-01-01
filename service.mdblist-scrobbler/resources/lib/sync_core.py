"""The watched and ratings sync, apart from Kodi and MDBList: this module only
works on plain values. jellyfin-plugin-mdblist and emby-plugin-mdblist have the
same logic (Sync/Core); tests/sync_scenarios.json holds all three to it.

It has three simple jobs:

1. The user changes something. It goes in a small saved queue with the time it
   was made, and stays there until MDBList has it.
2. MDBList changes something. Its journal says what, removals too, and the
   library gets that.
3. A title is added to the library. MDBList is asked about it, once, as the
   journal since the last sync says nothing about older watches and ratings. So
   is one whose other copy got a change that replaced one MDBList never had:
   nothing may have changed there, so its journal doesn't say.

When a title changed on both sides, the later watch wins, and otherwise the
later change.

For each library entry it remembers what that last had ("seen"). That tells an
added one from one seen before, and a watch or rating given while the add-on
wasn't running from one already sent.

An entry that lost its watch or rating, or is gone, is never taken here for the
user clearing it. Only what's queued is: a watch, when Kodi says so.

A title is a dict with type ("movie" or "episode"), ids (an episode's show's),
season, episode and episode_ids; in the library also copies. A value is None
(not watched / not rated), a rating, or for a watch its UTC date as
"YYYY-MM-DDTHH:MM:SS" ("" when unknown)."""
import datetime
from collections import namedtuple

WATCHED, RATINGS = "watched", "ratings"

BATCH_SIZE = 100

# How many titles are asked about in one sync: more are quicker to find in the
# full list
MAX_ASKED = 1000

# What MDBList can be asked by, in the order it looks up what it's sent: the
# answer has to be for the title a change would go to
LOOKUPS = (("movie", "imdb"), ("movie", "tmdb"), ("movie", "tvdb"), ("episode", "tmdb"), ("episode", "tvdb"))

# The order MDBList looks a title up in: the first id both sides have decides
# whether they are the same title
ID_ORDER = ("mdblist", "imdb", "tmdb", "trakt", "tvdb")

# The id a title is remembered by
KEY_ORDER = ("tmdb", "imdb", "tvdb", "trakt", "mdblist")

# More removals than this in one sync are held: they're more likely a library
# that wasn't read right
REMOVAL_MIN_BATCH = 15
REMOVAL_MAX_FRACTION = 0.30

# Dates this close are the same watch. A difference of exactly an hour is one
# that versions up to 1.3.16 saved on the other side of DST.
WATCHED_AT_TOLERANCE_SECONDS = 60
DST_SHIFT_SECONDS = 3600


def removal_limit(count):
    return max(REMOVAL_MIN_BATCH, int(count * REMOVAL_MAX_FRACTION))


# --- titles ------------------------------------------------------------------

def same_ids(ids, other):
    for provider in ID_ORDER:
        if ids.get(provider) not in (None, "") and other.get(provider) not in (None, ""):
            return str(ids[provider]) == str(other[provider])
    return False


def contradicts(ids, other):
    # As MDBList does, a TVDB id only counts without a better one
    same = any(p in ids and str(ids[p]) == str(other[p]) for p in ("imdb", "tmdb") if p in other)
    return any(p in ids and str(ids[p]) != str(v) and not (same and p == "tvdb") for p, v in other.items())


def is_other_episode(title, other):
    """Whether both have an episode id of the same provider, and none is the
    same: the numbers alone don't make them one episode."""
    ids = title["episode_ids"]
    same = [str(ids[p]) == str(v) for p, v in other["episode_ids"].items() if p in ids]
    return bool(same) and not any(same)


def is_same(title, other):
    """Whether titles that share a key (see _id_keys) are one: nothing says
    they aren't."""
    return not contradicts(title["ids"], other["ids"]) and not is_other_episode(title, other)


def _numbers(title):
    return "" if title["type"] == "movie" else ":{}:{}".format(title["season"], title["episode"])


def _id_keys(title):
    """One key per id, an episode's with its numbers."""
    return ["{}:{}:{}{}".format(title["type"], p, v, _numbers(title)) for p, v in title["ids"].items()]


def _episode_id_keys(title):
    return ["id:{}:{}".format(p, v) for p, v in title["episode_ids"].items()]


def title_key(title):
    """The key a title is remembered under; None without an id MDBList looks
    titles up by."""
    for provider in KEY_ORDER:
        if provider in title["ids"]:
            return "{}:{}:{}{}".format(title["type"], provider, title["ids"][provider], _numbers(title))
    return None


class TitleIndex:
    """Finds titles by those of another service, or of an earlier version of
    the library."""

    def __init__(self, titles=()):
        self._by_key = {}
        for title in titles:
            for key in _id_keys(title) + _episode_id_keys(title):
                self._by_key.setdefault(key, []).append(title)

    def _find(self, keys):
        return list({id(title): title for key in keys for title in self._by_key.get(key, ())}.values())

    def same(self, title):
        """Titles that are this one, as copies in the library are."""
        return [other for other in self._find(_id_keys(title)) if is_same(other, title)]

    def _exact(self, title):
        """Titles with nothing against them being this one: they share an id
        and contradict none, and an episode has the same numbers too."""
        own = title["episode_ids"]
        return [
            other for other in self._find(_id_keys(title)) if not contradicts(other["ids"], title["ids"])
            and (not (own or other["episode_ids"]) or same_ids(other["episode_ids"], own))]

    def find(self, title):
        """Every title that is this one. Without an exact one, an episode's own
        ids go first, as its numbers can differ between metadata sources."""
        return (self._exact(title) or self._find(_episode_id_keys(title))
                or [other for other in self._find(_id_keys(title)) if same_ids(other["ids"], title["ids"])])


def group_titles(records):
    """The library's titles: records that share an id become one, unless their
    other ids contradict it. Those MDBList can't look up are left out."""
    index, titles = {}, {}
    for record in records:
        candidates = {id(t): t for key in _id_keys(record) for t in index.get(key, ()) if id(t) in titles}
        matches = [t for t in candidates.values() if is_same(t, record)]
        if matches:
            title = matches[0]
        else:
            title = dict(record, ids=dict(record["ids"]), episode_ids=dict(record["episode_ids"]), copies=[])
            titles[id(title)] = title
        for other in [record] + matches[1:]:
            if not is_same(title, other):
                continue
            title["copies"] += other["copies"]
            for field in ("ids", "episode_ids"):
                title[field] = dict(other[field], **title[field])
            titles.pop(id(other), None)
        for key in _id_keys(title):
            found = index.setdefault(key, [])
            if not any(t is title for t in found):
                found.append(title)
    return [title for title in titles.values() if title_key(title)]


# --- values ------------------------------------------------------------------

def _parse(date):
    # Not strptime: it fails in Kodi once another add-on's interpreter ended
    return datetime.datetime(*(int(date[a:b]) for a, b in ((0, 4), (5, 7), (8, 10), (11, 13), (14, 16), (17, 19))))


def is_newer(date, than):
    """Whether a watch is a later one than another, not the same one with a
    slightly different date."""
    if not date or not than:
        return bool(date)
    seconds = (_parse(date) - _parse(than)).total_seconds()
    return seconds > WATCHED_AT_TOLERANCE_SECONDS and abs(seconds - DST_SHIFT_SECONDS) > WATCHED_AT_TOLERANCE_SECONDS


def is_new(kind, value, before):
    """Whether a library entry has something it didn't have before. Losing it
    isn't one."""
    return value is not None and (before is None or (is_newer(value, before) if kind == WATCHED else value != before))


def _wins(kind, change, remote):
    """Whether a change made in the library still has to be sent: the later
    watch wins, and otherwise the later change."""
    if remote is None:
        return True
    if kind == WATCHED and change["value"] is not None and remote.value is not None:
        return is_newer(change["value"], remote.value)
    return change["value"] != remote.value and (remote.at or "") <= change["at"]


def _needs_change(kind, copy, value, before):
    """Whether a library entry has to be changed to have a title's value. One
    with a later date is left alone: MDBList can have an earlier one for the
    same watch. So is one being played again, unless watched since."""
    if kind == RATINGS or value is None:
        return copy.value != value
    if copy.value is not None:
        return is_newer(value, copy.value)
    return not copy.partial or before is None or is_newer(value, copy.played_at)


class Copy:
    """One library entry of a title.
    key        identifies the entry, and changes when its file is replaced
    value      what the library has for it now
    partial    it was started and stopped partway: the library already moved
               its date, but that isn't a new watch
    played_at  when it was last played, also if that isn't a watch
    group      what episodes in one file share, when the library has one value
               for all of them
    ref        whatever the library needs to change it"""

    def __init__(self, key, value, partial=False, played_at=None, group=None, ref=None):
        self.key, self.value, self.partial, self.played_at, self.group, self.ref = key, value, partial, played_at, group, ref


# What MDBList has for a title now, None for nothing. at: when that was changed,
# if known.
Remote = namedtuple("Remote", "title value at")

Counts = namedtuple("Counts", "added removed applied full rejected")


# --- what is remembered ------------------------------------------------------

def seen_copy(title, value, ask=False, removed=False):
    """What a library entry had when last seen.
    title    the key of its title
    ask      MDBList has to be asked about it: a change there was missed, as
             the entry was gone or Kodi refused it
    removed  whether that change was a removal"""
    entry = {"title": title, "value": value}
    if ask:
        entry["ask"] = True
    if removed:
        entry["removed"] = True
    return entry


def queued_change(title, value, at):
    """A change made in the library that MDBList doesn't have yet. at: when it
    was made, UTC."""
    change = {"type": title["type"], "ids": dict(title["ids"]), "episode_ids": dict(title["episode_ids"]), "value": value, "at": at}
    if title["type"] == "episode":
        change.update(season=title["season"], episode=title["episode"])
    return change


def _change_key(title):
    """A title has one change waiting, the last. Two files can have the same
    numbers, but different episodes' ids."""
    own = sorted(title["episode_ids"].items())[:1]
    return title_key(title) + "".join("|{}:{}".format(*item) for item in own)


class StateUpdate:
    """Changes to the remembered state.
    seen       what library entries had, None for one to forget
    queued     changes to queue, each unless a later one is waiting
    done       changes MDBList has now, or doesn't need
    synced_at  the time the next sync's changes start from, None to leave it"""

    def __init__(self, seen=None, queued=(), done=(), synced_at=None, rejected=()):
        self.rejected = rejected
        self.seen, self.queued, self.done, self.synced_at = seen or {}, list(queued), list(done), synced_at

    def apply(self, seen, queue):
        for key, entry in self.seen.items():
            if entry is None:
                seen.pop(key, None)
            else:
                seen[key] = entry
        for change in self.queued:
            waiting = queue.get(_change_key(change))
            if waiting is None or change["at"] >= waiting["at"]:
                queue[_change_key(change)] = change
        for change in self.rejected:
            if _is_waiting(change, queue):
                queue[_change_key(change)]["rejected_once"] = True
        for change in self.done:
            # Not one queued since: only what was sent is done
            if _is_waiting(change, queue):
                del queue[_change_key(change)]


def _is_waiting(change, queue):
    waiting = queue.get(_change_key(change))
    return waiting is not None and (waiting["value"], waiting["at"]) == (change["value"], change["at"])


# --- the sync ----------------------------------------------------------------

class _Item:
    """A title, what MDBList has for it if known, and what was decided."""

    def __init__(self, title, queued):
        self.title, self.queued = title, queued
        self.remote = None  # what MDBList reported for it; None when it said nothing
        self.removed = False  # whether it was removed there since the last sync
        self.send = None  # the change to send
        self.has_target, self.target = False, None  # what its library entries should have

    def set_target(self, value):
        self.has_target, self.target = True, value

    @property
    def is_cleared(self):
        """Whether it's known to have no value."""
        return self.target is None if self.has_target else self.remote is not None and self.remote.value is None


def _is_better_row(title, row, than):
    """Two of MDBList's titles can match one episode: the one with its own id
    goes before the one with its numbers. Otherwise it's the later one."""
    def has_episode_id(other):
        own = title["episode_ids"]
        return any(p in own and str(own[p]) == str(v) for p, v in other.title["episode_ids"].items())

    if is_other_episode(title, row.title):
        return False
    return than is None or not has_episode_id(than) or has_episode_id(row)


class TitleSync:
    """The two-way sync of watched state or ratings.

    service, MDBList:
      read_changes(since)        [Remote], or None when they no longer go back that far
      read_all()                 [Remote] of every title watched or rated there
      ask(type, provider, ids)   {id: (value, at)} of those it knows, at most BATCH_SIZE
      send(changes, remove)      raises when it fails
    store, the remembered state:
      read()                     (seen, queue, synced_at)
      save(update)
    library, for sync():
      change(title, copy, value) whether it did, and what the copy has now"""

    def __init__(self, kind, service, store):
        self.kind, self.service, self.store = kind, service, store

    def queue(self, changes):
        """Queues changes just made in the library, so they aren't lost
        whatever happens to sending them. An entry without another value than
        before was only saved for some reason.

        changes: [(title with its one copy, when it was changed)], in order.
        Returns what was queued, for send()."""
        seen, queue, _ = self.store.read()
        by_title = {}
        for key, entry in seen.items():
            by_title.setdefault(entry["title"], set()).add(key)
        update = StateUpdate()
        for title, at in changes:
            key, copy = title_key(title), title["copies"][0]
            if key is None or copy.value == _last_value(seen, copy.key, key):
                continue
            change = queued_change(title, copy.value, at)
            # One of a copy with other ids is queued under another key
            replaced = TitleIndex(queue.values()).same(title)
            step = StateUpdate({copy.key: seen_copy(key, copy.value)}, [change],
                               [old for old in replaced if _change_key(old) != _change_key(change) and old["at"] <= at])
            if replaced:
                # MDBList never got that one, so it may have nothing to say
                # about this: the next sync has to ask for other copies
                for other in {k for own in _id_keys(title) for k in by_title.get(own, ())} - {copy.key}:
                    step.seen[other] = dict(seen_copy(seen[other]["title"], seen[other]["value"], True, copy.value is None))
            step.apply(seen, queue)
            by_title.setdefault(key, set()).add(copy.key)
            update.seen.update(step.seen)
            update.done = [old for old in update.done if old != change] + step.done
            update.queued.append(change)
        if update.seen:
            self.store.save(update)
        return update.queued

    def queue_rating(self, title, value, at):
        """Queues a rating given to a title, not to a library entry of it."""
        change = queued_change(title, value, at)
        replaced = TitleIndex(self.store.read()[1].values()).same(title)
        self.store.save(StateUpdate(None, [change], [old for old in replaced if _change_key(old) != _change_key(change)]))
        return change

    def send(self, changes):
        """Sends changes just queued, with those queued since: marking a whole
        show watched is one for each episode. Should it fail, the next sync
        does it."""
        queue = self.store.read()[1]
        # Not one that was sent or replaced by a later one since
        first = min((change["at"] for change in changes if _is_waiting(change, queue)), default=None)
        if first is not None:
            # An older one failed before: a sync has to compare it with MDBList
            self._send_batches([change for change in queue.values() if change["at"] >= first])

    def sync(self, library, records, server_time):
        """Syncs the whole library.

        records: every library entry, each as a title with one copy.
        server_time: MDBList's own time from before anything is read, which the
        next sync's changes start from.
        Returns the Counts, or None when there was no library to sync."""
        titles = group_titles(records)
        if not titles:
            # Kodi may still be loading its library: the news stays unread
            return None

        before, queue, since = self.store.read()
        seen = dict(before)
        index = TitleIndex(queue.values())
        items = [_Item(title, index.same(title)) for title in titles]
        # Changes still to be sent of titles no longer in the library
        taken = {id(change) for item in items for change in item.queued}
        items += [_Item(dict(change, copies=[]), [change]) for change in queue.values() if id(change) not in taken]

        news = self.service.read_changes(since) if since else None
        full = news is None
        if full:
            news = self.service.read_all()
        self._attach_news(items, news)
        self._mark_gone(items, seen, news)

        files = {}
        for item in items:
            for copy in item.title["copies"]:
                if copy.group is not None:
                    files.setdefault(copy.group, []).append((item, copy))
        added = [item for item in items if any(_is_added(item.title, copy, seen) for copy in item.title["copies"])]
        if not full:
            self._ask(added, files, seen)

        by_title = {}
        for entry in seen.values():
            by_title.setdefault(entry["title"], []).append(entry)
        for item in items:
            self._decide(item, seen, [e for key in _id_keys(item.title) for e in by_title.get(key, ())], server_time[:19])

        # Queued before anything is sent, so a failure loses nothing
        waiting = [item.send for item in items if item.send]
        self.store.save(StateUpdate(None, waiting, [c for item in items for c in item.queued if c is not item.send]))
        failure = None
        try:
            failed = self._send_batches(waiting)
            waiting = [change for change in waiting if _change_key(change) not in failed]
        except Exception as exception:
            # Those stay queued. The library still gets MDBList's changes.
            failure = exception

        applied = self._settle(library, items, files, seen)
        changed = {key: seen.get(key) for key in set(before) | set(seen) if seen.get(key) != before.get(key)}
        self.store.save(StateUpdate(changed, synced_at=server_time))
        if failure:
            raise failure
        removed = sum(1 for change in waiting if change["value"] is None)
        return Counts(len(waiting) - removed, removed, applied, full, len(failed))

    @staticmethod
    def _attach_news(items, news):
        by_title = {id(item.title): item for item in items}
        index = TitleIndex(item.title for item in items)
        for change in news:
            for item in (by_title[id(title)] for title in index.find(change.title)):
                if _is_better_row(item.title, change, item.remote):
                    item.remote, item.removed = change, change.value is None

    @staticmethod
    def _mark_gone(items, seen, news):
        """Entries not in the library now miss the news, so it's looked up when
        they or another copy of them are back."""
        here = {copy.key for item in items for copy in item.title["copies"]}
        gone = {}
        for key, entry in seen.items():
            if key not in here:
                gone.setdefault(entry["title"], []).append(key)
        for change in news:
            for key in (key for title in _id_keys(change.title) for key in gone.get(title, ())):
                seen[key] = seen_copy(seen[key]["title"], seen[key]["value"], True, change.value is None)

    def _ask(self, added, files, seen):
        """Asks about titles added to the library, which the changes since the
        last sync say nothing about. Also about the other episodes in a file
        when one was cleared on MDBList, now or before if Kodi refused it: the
        file is only cleared with all of them."""
        asked = {id(item.title): item for item in added}
        for file in files.values():
            if any(item.removed or (seen.get(copy.key) or {}).get("removed") for item, copy in file):
                asked.update((id(item.title), item) for item, _ in file if item.remote is None)
        for title, answer in self._read_titles([item.title for item in asked.values()]):
            item = asked[id(title)]
            if (item.remote is None or answer.value is not None) and _is_better_row(title, answer, item.remote):
                item.remote, item.removed = answer, False

    def _read_titles(self, titles):
        """What MDBList has for some titles, as [(title, Remote)]."""
        answers = {}
        for kind, provider in LOOKUPS if len(titles) <= MAX_ASKED else ():
            # One not found by its first id is asked about by the next
            left = {}
            for title in titles:
                value = title["ids" if kind == "movie" else "episode_ids"].get(provider)
                if title["type"] == kind and value is not None and id(title) not in answers:
                    left.setdefault(str(value), []).append(title)
            for batch in chunked(list(left)):
                for value, (answer, at) in self.service.ask(kind, provider, batch).items():
                    for title in left.get(value, ()):
                        answers[id(title)] = Remote(title, answer, at)

        # Those without an id to ask by, or that it doesn't know, and very many
        # at once, are looked for in its full list
        others = [title for title in titles if id(title) not in answers]
        if others:
            index = TitleIndex(others)
            for change in self.service.read_all():
                for title in index.find(change.title):
                    if _is_better_row(title, change, answers.get(id(title))):
                        answers[id(title)] = change
        return [(title, answers.get(id(title)) or Remote(title, None, None)) for title in titles]

    def _decide(self, item, seen, known, now):
        """What to send of a title, and what its library entries should have.
        known: what copies of it had when last seen."""
        remote = item.remote
        change = max(item.queued, key=lambda queued: queued["at"], default=None)
        added = False
        for copy in item.title["copies"]:
            last = seen.get(copy.key)
            if _is_added(item.title, copy, seen):
                # One can come with what an earlier copy had, as Kodi keeps
                # that. It isn't news, unless the title is another one.
                added = True
                new = copy.value is not None and not (copy.partial and remote and remote.value is not None) \
                    and not any(other["value"] == copy.value for other in known) \
                    and not (last and last["value"] == copy.value and ((remote and remote.value is not None) or item.removed))
            else:
                # Kodi keeps the watch of one played again, with another date
                new = is_new(self.kind, copy.value, last["value"]) and not (copy.partial and last["value"] is not None)
            at = copy.value if self.kind == WATCHED and copy.value else now
            if new and (change is None or at > change["at"]):
                change = queued_change(item.title, copy.value, at)

        if change is not None and _wins(self.kind, change, remote):
            item.send = change
            item.set_target(change["value"])
        elif remote and remote.value is not None:
            item.set_target(remote.value)
        elif item.removed or (change is not None and change["value"] is None) or (added and any(e.get("removed") for e in known)):
            item.set_target(None)

    def _settle(self, library, items, files, seen):
        """Gives the library entries their titles' values, and remembers what
        all have now. Returns how many were changed."""
        count, changed, refused = 0, set(), set()
        for item in items:
            for copy in item.title["copies"] if item.has_target else ():
                before = None if _is_added(item.title, copy, seen) else seen[copy.key]["value"]
                known = before if before is not None else (seen.get(title_key(item.title)) or {}).get("value")
                if not _needs_change(self.kind, copy, item.target, known):
                    continue
                # MDBList reports our own changes back too. What the entry had
                # before isn't news: cleared since, it stays that way.
                if copy.value is None and item.target is not None and before == item.target:
                    continue
                # Kodi has one watched state for all episodes in a file
                file = [(item, copy)] if copy.group is None else files[copy.group]
                if item.target is None and not all(other.is_cleared for other, _ in file):
                    continue
                done, stored = library.change(item.title, copy, item.target)
                if not done:
                    refused.add(copy.key)
                    continue
                count += 1
                for _, other in file:
                    other.value = stored
                    changed.add(other.key)

        here = set()
        for item in items:
            title = title_key(item.title)
            for copy in item.title["copies"]:
                here.add(copy.key)
                last, value = seen.get(copy.key), copy.value
                if copy.key not in changed and last and last["title"] == title and last["value"] is not None \
                        and (copy.partial or (self.kind == WATCHED and value is None and not (item.has_target and item.target is None))):
                    # A play stopped partway has moved the date, but isn't a
                    # watch. And why one was lost isn't known: if the user
                    # cleared it, Kodi says so, maybe only after this sync.
                    # Not for a rating: the same one can be given again.
                    value = last["value"]
                seen[copy.key] = seen_copy(title, value, copy.key in refused, copy.key in refused and item.target is None)

        # One that's gone and had nothing is as good as new when it's back. An
        # older version's says only what the title had: the library's say it now.
        titles = {key for item in items if item.title["copies"] for key in _id_keys(item.title)}
        for key in [k for k, e in seen.items() if k not in here and (e["value"] is None or (k == e["title"] and k in titles))]:
            del seen[key]
        return count

    def _send_batches(self, changes):
        failed = set()
        for remove in (False, True):
            for kind in ("movie", "episode"):
                for batch in chunked([c for c in changes if c["type"] == kind and (c["value"] is None) == remove]):
                    rejected = self.service.send(batch, remove)
                    failed.update(_change_key(change) for change in rejected)
                    retry = [change for change in rejected if not change.get("rejected_once")]
                    self.store.save(StateUpdate(done=[c for c in batch if c not in retry], rejected=retry))
        return failed


def _is_added(title, copy, seen):
    """Whether MDBList has to be asked about it: new, another title than
    before, or a change was missed."""
    last = seen.get(copy.key)
    return last is None or bool(last.get("ask")) or last["title"] != title_key(title)


def has_lost(title, seen):
    """Whether a library entry has nothing now, but had something before."""
    copy = title["copies"][0]
    return copy.value is None and not _is_added(title, copy, seen) and seen[copy.key]["value"] is not None


def _last_value(seen, copy_key, key):
    """What an entry had, or what an older version remembered its title had."""
    return (seen.get(copy_key) or seen.get(key) or {}).get("value")


def chunked(items, size=BATCH_SIZE):
    return [items[start:start + size] for start in range(0, len(items), size)]
