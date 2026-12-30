# Copyright 2026 Mohamed El Morabity
"""Client for the france.tv service."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from requests import RequestException, Session
from xbmc import Actor, getLocalizedString
from xbmcaddon import Addon
from xbmcgui import ListItem

if TYPE_CHECKING:
    from requests import Response

_API_URL = "https://api-mobile.yatta.francetv.fr"
# Type of the image for each Kodi artwork
_ART = {
    "clearlogo": "logo",
    "fanart": "background_16x9",
    "icon": "carre",
    "landscape": "vignette_16x9",
    "poster": "vignette_3x4",
    "thumb": "vignette_16x9",
}
_LOCATION_URL = "https://geo-info.ftven.fr/ws/edgescape.json"
_MIME_TYPES = {
    "dash": "application/dash+xml",
    "hls": "application/vnd.apple.mpegurl",
}
# The API tells the type of an element, but not the route of its page
_PAGES = {
    "categorie": "apps/categories/{url_complete}",
    "channel": "apps/channels/{channel_path}",
    "collection": "apps/collections/{collection_path}",
    "event": "apps/events/{url_complete}",
    "hub_podcasts": "apps/categories/{url_complete}",
    # A digital channel, such as Sport
    "live": "apps/channels/{channel_path}",
    "partner": "apps/partners/{partner_path}",
    "program": "apps/program/{program_path}",
    "region": "apps/regions/{region_path}/directs",
    "section": "apps/sub-categories/{section_path}",
    "sous_categorie": "apps/sub-categories/{url_complete}",
    "tag": "apps/tags/{tag_path}",
}
_PAGE_SIZE = 20
_PLAYER_URL = "https://k7.ftven.fr/videos"
# Text of the role of the people that Kodi has no field for
_ROLES = {
    "presenter": 30007,
    "creator": 30008,
    "reviewers": 30009,
    "voice_off": 30010,
}
_TIMEOUT = 30
# The video servers refuse the user agent of Kodi
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0"
)


class ApiError(Exception):
    """The service is unreachable or refused the request."""


class UnavailableError(ApiError):
    """The video cannot be played, for the reason given by the service."""


class Client:
    """Client for the catalogue and for the videos."""

    def __init__(self) -> None:
        """Prepare the requests."""
        self._session = Session()
        self._session.headers["User-Agent"] = _USER_AGENT

    # Read the answer of a service
    @staticmethod
    def _read(response: Response) -> dict[str, Any]:
        try:
            answer = response.json()
        except ValueError as error:
            # Something else may answer, such as the login page of a hotspot
            raise ApiError(response.status_code) from error

        if not response.ok:
            # Only the player gives a code, with a message for the user
            if "code" in answer:
                raise UnavailableError(answer["message"])
            raise ApiError(response.status_code)

        return answer

    # Request a page, a list or a video
    def _get(self, url: str, params: dict[str, str]) -> dict[str, Any]:
        try:
            response = self._session.get(url, params=params, timeout=_TIMEOUT)
        except RequestException as error:
            # Keep only the type: the message may hold the URL
            raise ApiError(type(error).__name__) from error

        return self._read(response)

    # Split a text into names, without the duplicates
    @staticmethod
    def _split(names: str | None, separator: str = ", ") -> list[str]:
        unique = dict.fromkeys((names or "").split(separator))
        return [name for name in unique if name]

    # Convert an element, unless it opens neither a page nor a video.
    # Return the item after its target: {"path": ...} for a page, or
    # {"video": ...} for a video.
    def _create_item(
        self, element: dict[str, Any]
    ) -> tuple[dict[str, str], ListItem] | None:
        source = element

        if element["type"] in _PAGES:
            path = _PAGES[element["type"]].format_map(element)
            target = {"path": path}
        else:
            # A live has the name and the video of its channel
            if element.get("is_live"):
                source = (
                    element.get("channel") or element.get("partner") or element
                )

            if not source.get("si_id"):
                return None

            target = {
                "video": source["si_id"],
                # Kodi never marks as watched a URL that ends with ".pvr"
                **({"live": ".pvr"} if element.get("is_live") else {}),
            }

        label = source.get("label") or source["title"]
        item = ListItem(label, offscreen=True)
        images = {
            # The last width is the largest
            image["type"]: list(image["urls"].values())[-1]
            # Each one replaces the images of the previous ones
            for owner in (
                element.get("partner"),
                element.get("channel"),
                element.get("event"),
                element.get("program"),
                element,
            )
            # The channel of a program is only a name
            if isinstance(owner, dict)
            for image in owner.get("images", [])
            if image["urls"]
            # Kodi would show it instead of the thumbnail of the video
            and (owner is element or image["type"] != "vignette_3x4")
        }
        item.setArt(
            {art: images[name] for art, name in _ART.items() if name in images}
        )

        # The description of a program may only promote the site
        plot = element.get("synopsis") or element.get("description") or ""
        # Some are in HTML
        soup = BeautifulSoup(plot, "html.parser")
        for tag in soup.find_all(["br", "li", "p"]):
            tag.append("\n")

        categories = [
            element.get("category"),
            *element.get("sub_categories", []),
        ]
        # Unlike a set, a dictionary keeps the order
        genres = dict.fromkeys(
            category["label"] for category in categories if category
        )

        roles = {
            field: Addon().getLocalizedString(text)
            for field, text in _ROLES.items()
        }
        actors = self._split(element.get("casting"))
        characters = (element.get("characters") or "").split(", ")
        if len(characters) != len(actors):
            # Nothing tells who plays whom
            characters = [""] * len(actors)

        cast = dict(zip(actors, characters))
        cast.update(
            {
                # An actor keeps the name of the character
                name: cast.get(name) or role
                for field, role in roles.items()
                for name in self._split(element.get(field))
            }
        )

        # For a live, these are about the program, not about the channel
        info = item.getVideoInfoTag()
        info.setTitle(element.get("title") or label)
        info.setTagLine(element.get("headline_title") or "")
        info.setPlot(soup.get_text().strip())
        info.setPlotOutline(element.get("medium_description") or "")
        info.setDuration(element.get("duration") or 0)
        info.setYear(element.get("production_year") or 0)
        info.setMpaa(element.get("rating_csa") or "")
        info.setGenres(list(genres))
        info.setCountries(self._split(element.get("production_countries")))
        info.setDirectors(self._split(element.get("director")))
        info.setWriters(self._split(element.get("scenarists")))
        info.setStudios(self._split(element.get("production_company"), " / "))
        info.setCast([Actor(name, role) for name, role in cast.items()])
        # A film on air has no program: show its title beside the channel
        title = element["title"] if element.get("is_live") else ""
        program = element.get("program") or {"label": title}
        info.setTvShowTitle(program["label"])
        if element.get("season"):
            info.setSeason(element["season"])
        if element.get("episode"):
            info.setEpisode(element["episode"])

        return target, item

    def get_items(
        self, path: str, section: str | None = None, page: str | None = None
    ) -> list[tuple[dict[str, str], ListItem]]:
        """Fetch what a page, one of its sections, or a list contains.

        Args:
            path: Path of the page or of the list.
            section: Identifier of the section, or its label if it has none.
                By default, the page gives its sections.
            page: Number of the page of a long section, from 0.

        Returns:
            What each item opens, and its list item. An item opens either a
            "video", or a "path" with its "section" and its "page" if any,
            which are the arguments to call this method with.

        Raises:
            ApiError: If the page cannot be fetched.
        """
        params = {"platform": "apps"}
        if page is not None:
            params.update(size=str(_PAGE_SIZE), page=page)

        answer = self._get(f"{_API_URL}/{path}", params)
        items = [
            pair
            for element in answer.get("items", [])
            if (pair := self._create_item(element))
        ]

        for candidate in answer.get("collections", []):
            # The TV guide would only open the pages of the channels
            if candidate["type"] == "epg_filter":
                continue

            # Some sections have no identifier
            key = str(candidate.get("id") or candidate["label"])
            contents = [
                pair
                for element in candidate.get("items", [])
                if (pair := self._create_item(element))
            ]
            target = {"path": path, "section": key}

            if key == section:
                # The service does not tell whether there is a next page
                if page is not None and len(candidate["items"]) == _PAGE_SIZE:
                    target["page"] = str(int(page) + 1)
                    item = ListItem(getLocalizedString(33078), offscreen=True)
                    contents.append((target, item))

                return contents

            # Leave out the sections that open nothing, such as the articles
            if section is None and contents:
                # Only the automatic lists have several pages
                if (
                    not candidate.keys() & {"id", "query_id"}
                    and candidate["type"] != "live"
                ):
                    target["page"] = "0"

                item = ListItem(candidate["label"], offscreen=True)
                items.append((target, item))

        return items

    def search(self, text: str) -> list[tuple[dict[str, str], ListItem]]:
        """Search the catalogue.

        Args:
            text: Text to search for.

        Returns:
            The programs, the collections and the videos found, as sections.

        Raises:
            ApiError: If the search fails.
        """
        query = urlencode({"term": text, "filters": "with-collections"})

        return self.get_items(f"apps/search?{query}")

    # Request the stream, and tell Kodi how to play it
    def _create_stream(self, video_id: str) -> ListItem:
        # The service only refuses a forbidden video if it knows the country
        location = self._get(_LOCATION_URL, {})["reponse"]["geo_info"]
        video = self._get(
            f"{_PLAYER_URL}/{video_id}",
            {
                "os": "android",
                "capabilities": "drm2",
                "country_code": location["country_code"],
            },
        )["video"]
        drm = video["drm"]

        headers = {"User-Agent": _USER_AGENT}
        properties = {
            "inputstream": "inputstream.adaptive",
            "inputstream.adaptive.manifest_headers": urlencode(headers),
            "inputstream.adaptive.stream_headers": urlencode(headers),
        }

        if drm["active"]:
            url = video["url"]
            body = {
                "id": video_id,
                "drm_type": drm["drm_type"],
                "license_type": drm["license_type"],
                "account_id": drm["account_id"],
            }

            try:
                response = self._session.post(
                    video["token"], json=body, timeout=_TIMEOUT
                )
            except RequestException as error:
                raise ApiError(type(error).__name__) from error

            license_headers = {
                **headers,
                "Content-Type": "application/octet-stream",
                "nv-authorizations": self._read(response)["token"],
            }
            # Kodi 21 does not have the "drm" property yet
            properties["inputstream.adaptive.drm_legacy"] = "|".join(
                [
                    "com.widevine.alpha",
                    drm["laUrl"],
                    urlencode(license_headers),
                ]
            )
        else:
            url = self._get(video["token"], {"url": video["url"]})["url"]
            # HLS videos have a key, which Kodi fetches with these headers
            properties["inputstream.adaptive.drm_legacy"] = (
                f"none||{urlencode(headers)}"
            )

        item = ListItem(path=url, offscreen=True)
        item.setMimeType(_MIME_TYPES[video["format"]])
        item.setContentLookup(False)
        item.setProperties(properties)

        return item

    def get_stream(self, video_id: str) -> ListItem:
        """Fetch the stream of a video or of a live.

        Call it right before playback: the URL and the DRM token expire.

        Args:
            video_id: Identifier of the video.

        Returns:
            The list item to play.

        Raises:
            UnavailableError: If the video cannot be played.
            ApiError: If the stream cannot be fetched.
        """
        try:
            return self._create_stream(video_id)
        except (KeyError, TypeError) as error:
            # A field is missing or empty
            raise ApiError(repr(error)) from error
