"""The on-demand store as the web player browses it: its pages' rails of titles, the film search, the rented titles."""

import time
from urllib.parse import parse_qs
from urllib.parse import quote
from urllib.parse import urlsplit

from resources.lib.provider import errors

# As the web player asks (seen 2026-12-23): a page's rails ten at a time, a rail's titles twenty
# (its "Összes" page; the provider refuses a rail's titles without a page size), the search's films ten.
RAILS_PAGE = 10
TITLES_PAGE = 20
SEARCH_PAGE = 10
# The web player's device type, which the rails' and the search's titles are for.
DEVICE = {"device_type": "WEB"}
# A page's slides (the web player's carousel at its top).
HIGHLIGHT = "HIGHLIGHT"
# What a rail's address ends with when it lists titles (the others: highlights, recordings, recommendations).
TITLES_END = "/assets"
# The store's answers and titles' watch actions, kept: browsing reopens the same rails, and each
# title's watch action is a call of its own (see watch_actions).
KEPT_TTL = 3600
WATCH_WORKERS = 3  # as provider.guide.EPG_WORKERS
# Of a watch action, what playing and the lists use (see personal.Personal.watch_action).
WATCH_FIELDS = ("program_id", "runtime_seconds", "end")
VIDEO_FIELDS = ("id", "video_id", "quality")
# The kept answers' keys: these prefixes and what they are of.
CATEGORIES_KEY = "categories"
PAGE_KEY = "page:"
FEATURED_KEY = "featured"
TITLES_KEY = "titles:"
# A title's watch action and whether it has a trailer (see _title_states).
STATES_KEY = "states:"


class Store:
    """The on-demand store's pages, rails, film search and rented titles, and which titles play now.

    :param auth: the client's auth.Auth
    :param kept: where answers are kept (a sharedfile.SharedJson, see core.STORE_FILE)
    :param title_videos: title_videos(program_id), a title's watch action and trailer (see personal.Personal.title_videos)
    """

    def __init__(self, auth, kept, title_videos):
        self._auth = auth
        self._kept = kept
        self._title_videos = title_videos

    def categories(self):
        """Return the web player's menu, [{"id", "page_id", "title"}], and its main page's id."""

        def fetch():
            data = self._auth.call(_end_point("home/root/categories"), "HOME", "ROOT_CATEGORIES", params=DEVICE)
            return [data.get("categories") or [], data.get("default_category_id")]

        return tuple(self._kept_answer(CATEGORIES_KEY, fetch))

    def rails(self, page):
        """Return a page's rails of titles, in its order: [{"id", "title", "name", "flow", "store_id", "end_point"}].

        "name" is the rail's English name, which its "Show all" link carries ("Action" for "Akció").

        :param page: one of categories()' (its "page_id" and "title")
        """
        return self._page_parts(page)["rails"]

    def featured(self):
        """Return the front page's slides that open a rail of titles: [{"title", "note", "image", "rail"}], in their order.

        The others open a title, a channel or another site (seen 2026-12-23: of 11 slides, the gift
        films' alone opened a rail). "note" is the slide's subtitle ("DECEMBER 23-TÓL 28-IG"), "image" its
        picture; "rail" as rails()'. [] without a front page.
        """
        menu, main = self.categories()
        front = next((c for c in menu if c.get("page_id") == main), None)
        if front is None:
            return []
        flow = _header(front.get("title") or "")

        def fetch():
            slides = []
            for highlights in self._page_parts(front)["highlights"]:
                path = _end_point("home/component/%s/highlights" % quote(highlights, safe=""))
                slides += self._auth.call(path, flow, "HIGHLIGHTS", params=DEVICE).get("highlights") or []
            return [found for found in (self._featured_slide(slide, front, flow) for slide in slides if _subpage(slide)) if found]

        return self._kept_answer(FEATURED_KEY, fetch)

    def _featured_slide(self, slide, front, flow):
        """Return a slide that opens a subpage as featured() does; None if the subpage is no rail of titles."""
        path = _end_point("home/component/%s" % quote(_subpage(slide), safe=""))
        component = self._auth.call(path, flow, _header(slide.get("title") or ""), params=DEVICE)
        if not _lists_titles(component):
            return None
        return {
            "title": slide.get("title") or component.get("title") or "",
            "note": slide.get("sub_title") or "",
            "image": slide.get("image") or "",
            "rail": _rail(component, front),
        }

    def _page_parts(self, page):
        """Return a page's {"rails": its rails of titles (see rails), "highlights": its slides' component ids}."""

        def fetch():
            parts, offset = {"rails": [], "highlights": []}, 0
            while offset >= 0:
                params = {"page_size": RAILS_PAGE, "offset": offset, "component_type": "all"}
                path = _end_point("home/page/%s" % quote(page["page_id"], safe=""))
                data = self._auth.call(path, "HOME", "PAGE_COMPONENTS", params=params)
                for component in data.get("components") or []:
                    if _lists_titles(component):
                        parts["rails"].append(_rail(component, page))
                    elif component.get("template_id") == HIGHLIGHT:
                        parts["highlights"].append(component["id"])
                offset = data.get("next_offset", -1)
            return parts

        return self._kept_answer(PAGE_KEY + page["page_id"], fetch)

    def titles(self, rail, offset=0):
        """Return a page of a rail's titles (TITLES_PAGE of them) and the next page's offset, -1 after the last.

        :param rail: one of rails()'
        """

        def fetch():
            params = dict(DEVICE, offset=offset, page_size=TITLES_PAGE, store_id=rail["store_id"])
            data = self._auth.call(_end_point(rail["end_point"]), rail["flow"], _header(rail["title"]), params=params)
            return [data.get("assets") or [], data.get("next_offset", -1)]

        return tuple(self._kept_answer("%s%s:%d" % (TITLES_KEY, rail["end_point"], offset), fetch))

    def rented(self):
        """Return the account's rented titles (the web's "Kikölcsönzött tartalmaim").

        Asked each time: a title is rented elsewhere (the web player, the TV box).
        """
        found, offset = [], 0
        while offset >= 0:
            params = dict(DEVICE, offset=offset, page_size=TITLES_PAGE)
            data = self._auth.call("/transaction/me/all", "HOME", "PURCHASES", params=params)
            found += data.get("assets") or []
            offset = data.get("next_offset", -1)
        return found

    def search_films(self, text, offset=0):
        """Return the films found by text (SEARCH_PAGE of them) and whether there are more: the web search's "Film" tab.

        Of every kind: on-demand titles and programmes on the channels (these have "station_ids").
        """
        params = dict(DEVICE, text_search=text, item_type="Movie", offset=offset, size=SEARCH_PAGE)
        data = self._auth.call("/search/items/v2", "SEARCH", "SEARCH_MOVIE", params=params)
        return data.get("movies") or [], bool(data.get("has_more_items"))

    def watch_actions(self, program_ids, fresh=()):
        """Return {program id: its watch action, or None if it cannot be watched now}, kept for KEPT_TTL.

        :param fresh: ids whose kept "none" is asked again (rented since, say)
        """
        return {i: state["watch"] for i, state in self._title_states(program_ids, fresh).items()}

    def with_trailers(self, program_ids):
        """Return those of the titles that have a trailer (see personal.Personal.trailer_action), as watch_actions keeps them."""
        return {i for i, state in self._title_states(program_ids).items() if state["has_trailer"]}

    def _title_states(self, program_ids, fresh=()):
        """Return {program id: {"watch": its watch action or None, "has_trailer": bool}}, kept for KEPT_TTL.

        A few at a time, as the guide's blocks; one the provider did not answer is left out, not kept.

        :param fresh: ids whose kept "no watch action" is asked again (rented since, say)
        """
        now = time.time()
        kept = self._kept.read().get("kept") or {}
        found = {}
        for i in program_ids:
            entry = kept.get(STATES_KEY + i)
            if entry and entry["at"] + KEPT_TTL > now and not (entry["data"]["watch"] is None and i in fresh):
                found[i] = entry["data"]
        wanted = [i for i in dict.fromkeys(program_ids) if i not in found]
        if not wanted:
            return found
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=WATCH_WORKERS) as pool:
            fetched = dict(zip(wanted, pool.map(self._fetch_state, wanted)))
        answered = {i: v for i, v in fetched.items() if v is not None}
        self._keep({STATES_KEY + i: v for i, v in answered.items()}, now)
        return dict(found, **answered)

    def _fetch_state(self, program_id):
        """Return a title's {"watch": its watch action with WATCH_FIELDS or None, "has_trailer": bool}; None if unanswered."""
        try:
            videos = self._title_videos(program_id)
        except errors.ApiError:
            return None
        watch = videos["watch"]
        if watch is not None:
            slim = {k: watch[k] for k in WATCH_FIELDS if k in watch}
            slim["video"] = {k: watch["video"][k] for k in VIDEO_FIELDS if k in watch["video"]}
            watch = slim
        return {"watch": watch, "has_trailer": videos["trailer"] is not None}

    def forget(self):
        """Forget the kept answers: what one account may watch is not another's (a logout)."""
        self._kept.change(lambda content: content.pop("kept", None))

    def _kept_answer(self, key, fetch):
        """Return fetch()'s answer, kept for KEPT_TTL under key."""
        now = time.time()
        entry = (self._kept.read().get("kept") or {}).get(key)
        if entry and entry["at"] + KEPT_TTL > now:
            return entry["data"]
        data = fetch()
        self._keep({key: data}, now)
        return data

    def _keep(self, answers, now):
        """Keep these answers ({key: data}) as of now; those older than KEPT_TTL are dropped."""
        if not answers:
            return

        def edit(content):
            kept = {k: e for k, e in (content.get("kept") or {}).items() if e["at"] + KEPT_TTL > now}
            kept.update({k: {"at": now, "data": data} for k, data in answers.items()})
            content["kept"] = kept

        self._kept.change(edit)


def _header(text):
    """Return text as the web player sends it in a header: upper case, percent-encoded (headers take ASCII only)."""
    return quote(text.upper(), safe="")


def _subpage(slide):
    """Return the component id a slide opens if it opens a subpage ("magiotv://subpage/<id>"); else None."""
    link = urlsplit((slide.get("cta") or {}).get("deeplink") or "")
    if link.netloc != "subpage":
        return None
    return link.path.strip("/") or None


def _lists_titles(component):
    return (component.get("content_details") or {}).get("end_point", "").endswith(TITLES_END)


def _end_point(name):
    """Return a store end point's path from its name as the rails give it ("home/component/<id>/assets")."""
    # Built, not written as a "/home/..." literal: kdk's py.absolute-path check takes that for a local path.
    return "/" + name.lstrip("/")


def _rail(component, page):
    link = (component.get("cta") or {}).get("deeplink") or ""
    name = next(iter(parse_qs(urlsplit(link).query).get("title") or []), "")
    return {
        "id": component["id"],
        "title": component.get("title") or "",
        "name": name,
        # Its titles are asked in the page's flow, as the web player does ("FILMPREMIER").
        "flow": _header(page.get("title") or ""),
        "store_id": component.get("store_id") or "",
        "end_point": component["content_details"]["end_point"],
    }
