import hashlib
import json
import os
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
from bs4 import BeautifulSoup, SoupStrainer
from resources.lib.rssaddon.abstract_rss_addon import AbstractRssAddon
from resources.lib.rssaddon.http_client import http_request
from resources.lib.rssaddon.http_status_error import HttpStatusError


class DeutschlandfunkAddon(AbstractRssAddon):

    __PLUGIN_ID__ = "plugin.audio.deutschlandfunk"

    URL_STREAM_DLF = "https://st01.sslstream.dlf.de/dlf/01/high/aac/stream.aac?aggregator=web"
    URL_STREAM_DFK = "https://st02.sslstream.dlf.de/dlf/02/high/aac/stream.aac?aggregator=web"
    URL_STREAM_NOVA = "https://st03.sslstream.dlf.de/dlf/03/high/aac/stream.aac?aggregator=web"

    URL_PODCASTS_DLF = "https://www.deutschlandfunk.de/podcasts"
    URL_PODCASTS_DFK = "https://www.deutschlandfunkkultur.de/program-and-podcast"
    URL_PODCASTS_NOVA = "https://www.deutschlandfunknova.de/podcasts"

    URL_HOME_DLF = "https://www.deutschlandfunk.de/"
    URL_HOME_DFK = "https://www.deutschlandfunkkultur.de/"
    URL_HOME_NOVA = "https://www.deutschlandfunknova.de/"

    PATH_DLF = "dlf"
    PATH_DLK = "dkultur"
    PATH_NOVA = "nova"
    PATH_PODCASTS = "podcasts"
    PATH_CURRENT = "aktuelles"
    PATH_TOPICS = "themen"

    addon = xbmcaddon.Addon(id=__PLUGIN_ID__)

    def __init__(self, addon_handle):

        super().__init__(addon_handle)

    def handle(self, argv: 'list[str]') -> None:

        if not self.check_disclaimer():
            xbmcplugin.endOfDirectory(
                handle=self.addon_handle, succeeded=False)
            return

        super().handle(argv)

    def check_disclaimer(self) -> bool:

        if self.addon.getSetting("agreement") == "1":
            return True

        agreed = xbmcgui.Dialog().yesno(
            self.addon.getLocalizedString(32158),
            self.addon.getLocalizedString(32159),
            nolabel=self.addon.getLocalizedString(32160),
            yeslabel=self.addon.getLocalizedString(32161))

        if agreed:
            self.addon.setSetting("agreement", "1")

        return agreed

    def _create_list_item(self, item):
        if item.get("_no_icon"):
            return xbmcgui.ListItem(label=item["name"])
        return super()._create_list_item(item)

    def _make_root_menu(self):

        nodes = [
            {
                "path": DeutschlandfunkAddon.PATH_DLF,
                "name": "Deutschlandfunk",
                "icon": os.path.join(
                    self.addon_dir, "resources", "assets", "icon_dlf.png"),
                "node": []
            },
            {
                "path": DeutschlandfunkAddon.PATH_DLK,
                "name": "Deutschlandfunk Kultur",
                "icon": os.path.join(
                    self.addon_dir, "resources", "assets", "icon_drk.png"),
                "node": []
            },
            {
                "path": DeutschlandfunkAddon.PATH_NOVA,
                "name": "Deutschlandfunk Nova",
                "icon": os.path.join(
                    self.addon_dir, "resources", "assets", "icon_nova.png"),
                "node": []
            }
        ]

        for entry in nodes:
            self.add_list_item(entry, "/")

        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def _make_station_menu(self, station):

        nodes = list()
        if DeutschlandfunkAddon.PATH_DLF == station:
            nodes.append({
                "path": "stream",
                "name": "Deutschlandfunk",
                "icon": os.path.join(
                        self.addon_dir, "resources", "assets", "icon_dlf.png"),
                "stream_url": DeutschlandfunkAddon.URL_STREAM_DLF,
                "type": "music",
                "specialsort": "top"
            })
            nodes.append({
                "path": DeutschlandfunkAddon.PATH_PODCASTS,
                "name": "Podcasts",
                "icon": os.path.join(
                        self.addon_dir, "resources", "assets", "icon_dlf_rss.png"),
                "node": []
            })

        elif DeutschlandfunkAddon.PATH_DLK == station:
            nodes.append({
                "path": "stream",
                "name": "Deutschlandfunk Kultur",
                "icon": os.path.join(
                        self.addon_dir, "resources", "assets", "icon_drk.png"),
                "stream_url": DeutschlandfunkAddon.URL_STREAM_DFK,
                "type": "music",
                "specialsort": "top"
            })
            nodes.append({
                "path": DeutschlandfunkAddon.PATH_PODCASTS,
                "name": "Podcasts",
                "icon": os.path.join(
                        self.addon_dir, "resources", "assets", "icon_drk_rss.png"),
                "node": []
            })

        elif DeutschlandfunkAddon.PATH_NOVA == station:
            nodes.append({
                "path": "stream",
                "name": "Deutschlandfunk Nova",
                "icon": os.path.join(
                        self.addon_dir, "resources", "assets", "icon_nova.png"),
                "stream_url": DeutschlandfunkAddon.URL_STREAM_NOVA,
                "type": "music",
                "specialsort": "top"
            })
            nodes.append({
                "path": DeutschlandfunkAddon.PATH_PODCASTS,
                "name": "Podcasts",
                "icon": os.path.join(
                        self.addon_dir, "resources", "assets", "icon_nova_rss.png"),
                "node": []
            })

        if nodes:
            station_icon = os.path.splitext(nodes[0]["icon"])[0]
            nodes.insert(1, {
                "path": self.PATH_CURRENT,
                "name": self.addon.getLocalizedString(32102),
                "icon": station_icon + "_current.png",
                "node": []
            })
            nodes.insert(2, {
                "path": self.PATH_TOPICS,
                "name": self.addon.getLocalizedString(32104),
                "icon": station_icon + "_topics.png",
                "node": []
            })

        for entry in nodes:
            self.add_list_item(entry, "/%s" % station)

        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def _parse_current(self, path, url, nova=False, nova_topic=False):

        try:
            data, _cookies = http_request(self.addon, url)
            soup = BeautifulSoup(
                data, "html.parser", parse_only=SoupStrainer("main"))
            main = soup.find("main")
            publication_dates = (self._nova_publication_dates(main, url)
                                 if main and nova_topic else None)
        except HttpStatusError as error:
            xbmc.log("HTTP Status Error: %s, path=%s" %
                     (error.message, path), xbmc.LOGERROR)
            xbmcgui.Dialog().notification(
                self.addon.getLocalizedString(32151), error.message)
            xbmcplugin.endOfDirectory(self.addon_handle, succeeded=False)
            return

        if not main:
            xbmc.log("Homepage has no main content: %s" % url, xbmc.LOGERROR)
            xbmcgui.Dialog().notification(
                self.addon.getLocalizedString(32102),
                self.addon.getLocalizedString(32156))
            xbmcplugin.endOfDirectory(self.addon_handle, succeeded=False)
            return

        self._render_current(path, url, main, nova, publication_dates=publication_dates)

    def _render_current(self, path, url, main, nova=False, sort_by_date=True,
                        publication_dates=None):
        selector = "button.jp-option-play" if nova else "button.js-audio"
        seen = set()

        def is_teaser(tag):
            classes = tag.get("class", [])
            return any(c in classes for c in (
                "teaser", "banner", "b-article-teaser",
                "b-teaser-m", "b-teaser-l", "b-teaser-xl"))

        def parse_datetime(value):
            if not value:
                return None
            value = str(value).strip()
            try:
                parsed = datetime.fromisoformat(
                    value.replace("Z", "+00:00"))
                return parsed.replace(tzinfo=None)
            except (TypeError, ValueError):
                pass
            try:
                parsed = parsedate_to_datetime(value)
                return parsed.replace(tzinfo=None) if parsed else None
            except (TypeError, ValueError, OverflowError):
                return None

        def date_from_tag(tag, source, title):
            if not tag:
                return None

            for attr in (
                    "datetime", "data-datetime", "data-date", "data-time",
                    "data-published", "data-publication-date",
                    "data-publicationdatetime", "data-broadcast-datetime",
                    "content"):
                parsed = parse_datetime(tag.get(attr))
                if parsed:
                    return parsed

            for script in tag.find_all("script", attrs={"data-json": True}):
                try:
                    data = json.loads(script.get("data-json", "{}"))
                    value = data.get("value", {})
                    if value.get("__typename") != "Audio":
                        continue
                    if (value.get("audioUrl") not in (None, source)
                            and value.get("downloadUrl") not in (None, source)
                            and value.get("title") not in (None, title)):
                        continue
                    for key in (
                            "publicationDateTimeFormattedPodcast",
                            "broadcastDateTime",
                            "firstPublicationDateTimeFormattedPodcast"):
                        parsed = parse_datetime(value.get(key))
                        if parsed:
                            return parsed
                except (json.JSONDecodeError, AttributeError, TypeError):
                    continue

            text = tag.get_text(" ", strip=True)
            iso_match = re.search(
                r"(20\d{2}-\d{2}-\d{2}T\d{2}:?\d{2}:?\d{2}"
                r"(?:[.,]\d+)?(?:[+-]\d{2}:?\d{2}|Z)?)",
                text)
            if iso_match:
                parsed = parse_datetime(iso_match.group(1))
                if parsed:
                    return parsed

            german_match = re.search(
                r"(\d{1,2})\.(\d{1,2})\.(20\d{2})"
                r"(?:,\s*(\d{1,2}):(\d{2})\s*Uhr)?",
                text)
            if german_match:
                day, month, year = (
                    int(german_match.group(1)),
                    int(german_match.group(2)),
                    int(german_match.group(3)))
                hour = int(german_match.group(4) or 0)
                minute = int(german_match.group(5) or 0)
                try:
                    return datetime(year, month, day, hour, minute)
                except ValueError:
                    pass

            return None

        def date_from_entry(button, teaser, source, title):
            parsed = date_from_tag(button, source, title)
            if parsed:
                return parsed
            parsed = date_from_tag(teaser, source, title)
            if parsed:
                return parsed

            for ancestor in button.parents:
                if ancestor.name in ("main", "body", "[document]"):
                    break
                parsed = date_from_tag(ancestor, source, title)
                if parsed:
                    return parsed

            filename_match = re.search(
                r"(20\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})", source)
            if not filename_match:
                filename_match = re.search(
                    r"_(20\d{2})(\d{2})(\d{2})(?:_|$)", source)
            if filename_match:
                try:
                    year, month, day = (
                        int(filename_match.group(1)),
                        int(filename_match.group(2)),
                        int(filename_match.group(3)))
                    if len(filename_match.groups()) >= 5:
                        hour, minute = (
                            int(filename_match.group(4)),
                            int(filename_match.group(5)))
                    else:
                        hour, minute = 0, 0
                    return datetime(year, month, day, hour, minute)
                except ValueError:
                    pass

            path_match = re.search(
                r"/(20\d{2})/(\d{1,2})/(\d{1,2})(?:/|$)", source)
            if path_match:
                try:
                    return datetime(
                        int(path_match.group(1)),
                        int(path_match.group(2)),
                        int(path_match.group(3)))
                except ValueError:
                    pass
            return None

        entries = []

        for button in main.select(selector):
            if button.get("data-islive") == "1":
                continue

            source = button.get("data-mp3" if nova else "data-audio-src")
            title = button.get("data-title" if nova else "data-audio-title")
            if not source or not title:
                xbmc.log("Incomplete homepage audio button: %s" % url, xbmc.LOGWARNING)
                continue

            source = urljoin(url, source)
            if urlparse(source).scheme not in ("http", "https") or not urlparse(source).netloc:
                xbmc.log("Invalid homepage audio URL: %s" % source, xbmc.LOGWARNING)
                continue
            if source in seen:
                continue
            seen.add(source)

            teaser = button.find_parent(is_teaser)
            heading = teaser.find(["h1", "h2", "h3", "h4"]) if teaser else None
            image = teaser.find("img") if teaser else None
            icon = button.get("data-audioimage") or (image.get("src") if image else None)
            if not icon and nova:
                icon = button.get("data-cover")

            entry = {
                "path": str(len(seen)),
                "name": heading.get_text(" ", strip=True) if heading else title,
                "stream_url": source,
                "type": "music"
            }
            if icon:
                entry["icon"] = urljoin(url, icon)
            duration = button.get("data-audio-duration")
            if duration and duration.isdigit():
                entry["duration"] = int(duration)
            date = (publication_dates.get(source) if publication_dates is not None
                    else date_from_entry(button, teaser, source, title))
            if date:
                entry["date"] = date
            entries.append(entry)

        if sort_by_date:
            entries.sort(
                key=lambda entry: entry.get("date", datetime.min),
                reverse=True)

        for index, entry in enumerate(entries):
            entry["path"] = str(index + 1)
            self.add_list_item(entry, path)

        if not seen:
            xbmc.log("No playable homepage audio found: %s" % url, xbmc.LOGWARNING)
            xbmcgui.Dialog().notification(
                self.addon.getLocalizedString(32102),
                self.addon.getLocalizedString(32156))
        elif entries:
            xbmcplugin.addSortMethod(
                self.addon_handle, xbmcplugin.SORT_METHOD_DATE if sort_by_date
                else xbmcplugin.SORT_METHOD_NONE)

        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def _collection_error(self, message):
        xbmc.log(message, xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            self.addon.getLocalizedString(32151),
            self.addon.getLocalizedString(32157))
        xbmcplugin.endOfDirectory(self.addon_handle, succeeded=False)

    def _nova_publication_dates(self, main, base_url):
        dates = {}
        articles = {}
        for button in main.select("button.jp-option-play[data-mp3][data-title]"):
            if (button.get("data-islive") == "1"
                    or not button.get("data-mp3") or not button.get("data-title")):
                continue
            source = urljoin(base_url, button["data-mp3"])
            teaser = button.find_parent(class_="teaser")
            link = teaser.select_one(".teaser__title h3 a[href]") if teaser else None
            article_url = urljoin(base_url, link["href"]) if link else ""
            parsed = urlparse(article_url)
            if (not link or parsed.scheme not in ("http", "https")
                    or parsed.hostname != urlparse(self.URL_HOME_NOVA).hostname):
                xbmc.log("No Nova article for audio: %s" % source, xbmc.LOGWARNING)
                continue
            if article_url not in articles:
                data, _cookies = http_request(self.addon, article_url)
                article = BeautifulSoup(data, "html.parser")
                date = None
                for script in article.select('script[type="application/ld+json"]'):
                    try:
                        metadata = json.loads(script.string or "")
                        if isinstance(metadata, dict) and metadata.get("@type") == "Article":
                            date = datetime.fromisoformat(metadata["datePublished"]).replace(tzinfo=None)
                            break
                    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                        continue
                if not date:
                    xbmc.log("No publication date on Nova article: %s" % article_url,
                             xbmc.LOGWARNING)
                articles[article_url] = date
            dates[source] = articles[article_url]
        return dates

    def _parse_navigation_topics(self, path, nova=False, topic_id=None):
        url = self.URL_HOME_NOVA if nova else self.URL_HOME_DLF
        try:
            data, _cookies = http_request(self.addon, url)
        except HttpStatusError as error:
            xbmc.log("HTTP Status Error: %s, path=%s" %
                     (error.message, path), xbmc.LOGERROR)
            xbmcgui.Dialog().notification(
                self.addon.getLocalizedString(32151), error.message)
            xbmcplugin.endOfDirectory(self.addon_handle, succeeded=False)
            return

        soup = BeautifulSoup(data, "html.parser")
        if nova:
            flyout = soup.select_one("li.nav-topics ul.nav--sub")
            links = flyout.select("a[href]") if flyout else []
        else:
            heading = next((link for link in soup.select(
                "nav.b-navigation a.navigation-expand-button")
                if link.get_text(" ", strip=True) == "Themen"), None)
            flyout = heading.find_parent("li", class_="navigation-list-item") if heading else None
            links = flyout.select("a.navigation-sub-link[href]") if flyout else []
        topics = {}
        for link in links:
            name = link.get_text(" ", strip=True)
            topic_url = urljoin(url, link["href"])
            parsed = urlparse(topic_url)
            if not name or parsed.scheme not in ("http", "https") or not parsed.netloc:
                continue
            key = hashlib.sha256(topic_url.encode("utf-8")).hexdigest()
            if key not in topics:
                topics[key] = (name, topic_url)

        if not topics:
            self._collection_error("No navigation topics found: %s" % url)
            return
        if topic_id:
            topic = topics.get(topic_id)
            if not topic:
                self._collection_error("Navigation topic not found: %s" % topic_id)
                return
            if nova:
                self._parse_current(path, topic[1], nova=True, nova_topic=True)
            else:
                self._parse_current(path, topic[1])
            return

        for key, (name, _url) in sorted(topics.items(), key=lambda item: item[1][0].casefold()):
            self.add_list_item({"path": key, "name": name, "node": [], "_no_icon": True}, path)
        xbmcplugin.addSortMethod(self.addon_handle, xbmcplugin.SORT_METHOD_LABEL)
        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def _collection_sections(self, main):
        selector = "section.b-section-carousel-teaser-medium-and-large"
        heading_selector = ".section-carousel-teaser-medium-and-large-heading .section-heading-label"
        for section in main.select(selector):
            heading = section.select_one(heading_selector)
            if heading:
                name = heading.get_text(" ", strip=True)
                if name:
                    yield hashlib.sha256(name.encode("utf-8")).hexdigest(), name, section

    def _parse_collections(self, path, section_id=None):
        url = self.URL_HOME_DFK
        try:
            data, _cookies = http_request(self.addon, url)
        except HttpStatusError as error:
            xbmc.log("HTTP Status Error: %s, path=%s" %
                     (error.message, path), xbmc.LOGERROR)
            xbmcgui.Dialog().notification(
                self.addon.getLocalizedString(32151), error.message)
            xbmcplugin.endOfDirectory(self.addon_handle, succeeded=False)
            return

        main = BeautifulSoup(
            data, "html.parser", parse_only=SoupStrainer("main")).find("main")
        if not main:
            self._collection_error("Homepage has no main content: %s" % url)
            return

        sections = list(self._collection_sections(main))
        if section_id:
            section = next((section for key, _name, section in sections
                            if key == section_id), None)
            if section is None:
                self._collection_error("Homepage section not found: %s" % section_id)
            else:
                self._render_current(path, url, section, sort_by_date=False)
            return

        seen = set()
        for key, name, section in sorted(sections, key=lambda section: section[1].casefold()):
            if key in seen:
                continue
            seen.add(key)
            image = section.find("img")
            entry = {"path": key, "name": name, "node": []}
            if image and image.get("src"):
                entry["icon"] = urljoin(url, image["src"])
            self.add_list_item(entry, path)
        if not seen:
            self._collection_error("No homepage sections found: %s" % url)
            return
        xbmcplugin.addSortMethod(self.addon_handle, xbmcplugin.SORT_METHOD_LABEL)
        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def _parse_nova(self, path):

        _BASE_URL = "https://www.deutschlandfunknova.de/podcast/"

        # download html site with podcast overview
        _data, _cookies = http_request(self.addon, self.URL_PODCASTS_NOVA)

        # parse site and read podcast meta data kindly provided as js
        soup = BeautifulSoup(_data, 'html.parser')
        _casts = soup.select('li.item')

        for _cast in _casts:

            _href = _cast.a.get("href")
            _path = _href.replace("/podcasts/download/", "")
            _img = _cast.img

            entry = {
                "path": _path,
                "name": _img.get("alt"),
                "icon": _img.get("src"),
                "params": [
                    {
                        "rss": _BASE_URL + _path
                    }
                ],
                "node": []
            }
            self.add_list_item(entry, path)

        xbmcplugin.addSortMethod(
            self.addon_handle, xbmcplugin.SORT_METHOD_LABEL)

        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def _parse_dlf(self, path, url):

        # download html site with podcast overview
        _data, _cookies = http_request(self.addon, url)

        soup = BeautifulSoup(
            _data, "html.parser", parse_only=SoupStrainer("main"))
        main = soup.find("main")
        _script_js_client_queries = main.find_all(
            "script", class_="js-client-queries")

        entries = list()
        _img_src = None

        for _script in _script_js_client_queries:

            if not _script.has_attr("data-json"):
                continue

            try:
                _data_json = json.loads(_script["data-json"])
                if "value" not in _data_json or "__typename" not in _data_json["value"]:
                    continue

                if _data_json["value"]["__typename"] == "Image":
                    _img_src = _data_json["value"]["src"]

                elif _data_json["value"]["__typename"] == "Teaser" and "pathPodcast" in _data_json["value"]:
                    if not _data_json["value"]["pathPodcast"] or not _data_json["value"]["pathPodcast"].endswith(".xml"):
                        continue

                    entry = {
                        "path": _data_json["value"]["sophoraId"],
                        "name": _data_json["value"]["title"],
                        "icon": _img_src,
                        "params": [
                            {
                                "rss": _data_json["value"]["pathPodcast"]
                            }
                        ],
                        "node": []
                    }
                    entries.append(entry)

            except:
                _img_src = None

        uniq_entries = {entries[i]["params"][0]["rss"]: entries[i] for i in range(len(entries))}
        uniq_entries = [uniq_entries[e] for e in uniq_entries]
        uniq_entries.sort(key=lambda e: e["name"])

        for entry in uniq_entries:
            self.add_list_item(entry, path)

        xbmcplugin.addSortMethod(
            self.addon_handle, xbmcplugin.SORT_METHOD_LABEL)

        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def route(self, path, url_params=None):

        splitted_path = [n for n in path.split("/") if n != ""]
        if (len(splitted_path) in (2, 3)
                and splitted_path[1] == self.PATH_TOPICS
                and splitted_path[0] in (self.PATH_DLF, self.PATH_DLK, self.PATH_NOVA)):
            section_id = splitted_path[2] if len(splitted_path) == 3 else None
            if splitted_path[0] in (self.PATH_DLF, self.PATH_NOVA):
                self._parse_navigation_topics(
                    path, nova=splitted_path[0] == self.PATH_NOVA, topic_id=section_id)
            else:
                self._parse_collections(path, section_id=section_id)
            return
        home_urls = {
            self.PATH_DLF: self.URL_HOME_DLF,
            self.PATH_DLK: self.URL_HOME_DFK,
            self.PATH_NOVA: self.URL_HOME_NOVA
        }
        if (len(splitted_path) == 2 and splitted_path[1] == self.PATH_CURRENT
                and splitted_path[0] in home_urls):
            station = splitted_path[0]
            self._parse_current(path, home_urls[station], nova=station == self.PATH_NOVA)

        elif len(splitted_path) == 2 and splitted_path[1] == DeutschlandfunkAddon.PATH_PODCASTS:

            if splitted_path[0] == DeutschlandfunkAddon.PATH_DLF:
                self._parse_dlf(path, self.URL_PODCASTS_DLF)

            elif splitted_path[0] == DeutschlandfunkAddon.PATH_DLK:
                self._parse_dlf(path, self.URL_PODCASTS_DFK)

            elif splitted_path[0] == DeutschlandfunkAddon.PATH_NOVA:
                self._parse_nova(path)

        elif len(splitted_path) == 1 and splitted_path[0] in [DeutschlandfunkAddon.PATH_DLF, DeutschlandfunkAddon.PATH_DLK, DeutschlandfunkAddon.PATH_NOVA]:
            self._make_station_menu(splitted_path[0])

        else:
            self._make_root_menu()
