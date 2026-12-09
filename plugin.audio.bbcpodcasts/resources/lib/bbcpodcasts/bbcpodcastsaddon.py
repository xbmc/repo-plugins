import json
import os
import base64

import xbmcgui
import xbmcplugin
from resources.lib.rssaddon.abstract_rss_addon import AbstractRssAddon
from resources.lib.rssaddon.http_client import http_request


class BbcPodcastsAddon(AbstractRssAddon):

    API_BASE = "https://rms.api.bbc.co.uk"
    API_SPEECH = "/v2/experience/inline/speech"
    RSS_URL_PATTERN = "https://podcasts.files.bbci.co.uk/%s.rss"

    def __init__(self, addon_handle) -> None:

        super().__init__(addon_handle)

    def _make_root_menu(self) -> None:

        entries = list()
        entries += self._get_entries_for_categories()

        for entry in entries:
            self.add_list_item(entry, "")

        xbmcplugin.addSortMethod(
            self.addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.addSortMethod(
            self.addon_handle, xbmcplugin.SORT_METHOD_LABEL)

        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=True)

    def _make_menu(self, path: str, params: 'dict[str]') -> None:

        if path.endswith("/"):
            path = path[:-1]

        entries = self._get_podcasts(path, params)
        for entry in entries:
            self.add_list_item(entry, path)

        xbmcplugin.addSortMethod(
            self.addon_handle, xbmcplugin.SORT_METHOD_UNSORTED)
        xbmcplugin.addSortMethod(
            self.addon_handle, xbmcplugin.SORT_METHOD_LABEL)

        xbmcplugin.endOfDirectory(self.addon_handle, updateListing=False)

    def _get_podcasts(self, url: str, params: 'dict[str]') -> 'list[dict]':

        params = dict(params)
        normalized_params = dict()
        for key, values in params.items():
            value = values[0] if isinstance(values, (list, tuple)) and values else ""
            padded_value = value + "=" * (-len(value) % 4)
            try:
                decoded = base64.urlsafe_b64decode(padded_value).decode("utf-8")
                canonical = base64.urlsafe_b64encode(decoded.encode("utf-8")).decode("utf-8").rstrip("=")
                if canonical == value.rstrip("="):
                    value = decoded
            except (ValueError, UnicodeDecodeError, base64.binascii.Error):
                pass
            normalized_params[key] = [value]

        params = normalized_params
        if "limit" in params:
            try:
                page_limit = min(max(int(params["limit"][0]), 1), 50)
            except (TypeError, ValueError, IndexError):
                page_limit = 50
        else:
            page_limit = 50
        params["limit"] = [str(page_limit)]

        try:
            offset = max(int(params.get("offset", ["0"])[0]), 0)
        except (TypeError, ValueError, IndexError):
            offset = 0
        params["offset"] = [str(offset)]

        url_param = "?%s" % "&".join(
            ["%s=%s" % (k, params[k][0]) for k in params]) if len(params) > 0 else ""
        url = self.API_BASE + "/" + "/".join(url.split("/")[2:])
        entries = list()
        seen_podcast_ids = set()
        show_uncertain = str(self.addon.getSetting("show_uncertain")).lower() in ("true", "1")
        _data, _cookies = http_request(self.addon, url + url_param)
        _json = json.loads(_data)

        for _d in _json.get("data", []):
            podcast_id = None
            has_media = True

            if _d.get("type") == "container_item":
                podcast_id = _d.get("id")
            else:
                container = _d.get("container")
                download = _d.get("download")

                if not container or not isinstance(container, dict):
                    continue

                podcast_id = container.get("id")
                if isinstance(download, dict):
                    quality_variants = download.get("quality_variants")
                    if isinstance(quality_variants, dict):
                        has_media = any(
                            isinstance(variant, dict) and variant.get("file_url")
                            for variant in quality_variants.values()
                        )
                    else:
                        has_media = False
                else:
                    has_media = False

            titles = _d.get("titles")
            if not podcast_id or not isinstance(titles, dict) or not titles.get("primary"):
                continue
            if not has_media and not show_uncertain:
                continue
            if podcast_id in seen_podcast_ids:
                continue
            seen_podcast_ids.add(podcast_id)
            if _d.get("type") != "container_item":
                container = _d.get("container")
                if isinstance(container, dict) and container.get("title"):
                    podcast_name = container["title"]
                else:
                    podcast_name = titles["primary"]
            else:
                podcast_name = titles["primary"]

            image_url = _d.get("image_url")
            entry = {
                "path": "",
                "name": podcast_name + ("" if has_media else " ˟"),
                "icon": image_url.replace("{recipe}", "896x896") if isinstance(image_url, str) else "",
                "type": "music",
                "params": [
                    {
                        "rss": self.RSS_URL_PATTERN % podcast_id
                    }
                ],
                "node": []
            }
            entries.append(entry)

        entries.sort(key=lambda entry: entry["name"].lower())

        total = _json.get("total")
        if isinstance(total, int) and total > page_limit:
            page_params = dict(params)

            if offset > 0:
                previous_offset = max(offset - page_limit, 0)
                previous_params = dict(page_params)
                previous_params["offset"] = [str(previous_offset)]
                previous_params["limit"] = [str(page_limit)]
                entries.insert(0, {
                    "path": "",
                    "name": self.addon.getLocalizedString(32002) % (offset // page_limit),
                    "icon": os.path.join(self.addon_dir, "resources", "assets", "icon_arrow_left.png"),
                    "params": [{key: value[0]} for key, value in previous_params.items()],
                    "node": []
                })

            if offset + page_limit < total:
                next_offset = offset + page_limit
                next_params = dict(page_params)
                next_params["offset"] = [str(next_offset)]
                next_params["limit"] = [str(page_limit)]
                entries.append({
                    "path": "",
                    "name": self.addon.getLocalizedString(32003) % ((offset // page_limit) + 2),
                    "icon": os.path.join(self.addon_dir, "resources", "assets", "icon_arrow_right.png"),
                    "params": [{key: value[0]} for key, value in next_params.items()],
                    "node": []
                })

        return entries

    def _get_entries_for_categories(self) -> 'list[dict]':

        _data, _cookies = http_request(
            self.addon, "%s%s" % (self.API_BASE, self.API_SPEECH))
        _json = json.loads(_data)

        result = list()

        for _d in _json["data"]:

            if _d.get("type") != "inline_display_module" or not _d.get("uris"):
                continue

            title = _d.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            _name = title.strip()

            pagination = _d["uris"].get("pagination")
            if not isinstance(pagination, dict) or not pagination.get("uri"):
                continue

            _path: str = pagination["uri"]
            _path = _path.replace("{offset}", str(
                pagination.get("offset", 0)))
            if _name == "All Podcasts":
                continue
            pagination_total = pagination.get("total", 0)
            page_limit = 50 if isinstance(pagination_total, int) and pagination_total > 0 else 0
            if page_limit <= 0:
                continue
            _path = _path.replace("{limit}", str(
                page_limit))
            _data = "data" in _d and type(_d["data"]) == list

            if _path and _name and _data:
                result.append({
                    "path": "/__CATEGORIES__%s" % _path,
                    "name": _name,
                    "icon": os.path.join(self.addon_dir, "resources", "assets", "icon_category.png"),
                    "node": []
                })

        return result

    def check_disclaimer(self) -> bool:

        if self.addon.getSetting("agreement") != "1":
            answer = xbmcgui.Dialog().yesno(self.addon.getLocalizedString(32005),
                                            self.addon.getLocalizedString(32010))

            if answer:
                self.addon.setSetting("agreement", "1")
                return True
            else:
                return False

        else:
            return True

    def route(self, path: str, url_params=None) -> None:

        if url_params is None:
            submodule_params = getattr(self, "params", {})
            url_params = {
                key: [value] if isinstance(value, (list, tuple)) else [str(value)]
                for key, value in submodule_params.items()
            }

        if path in ["/"]:
            self._make_root_menu()

        elif "__CATEGORIES__" in path:
            self._make_menu(path, url_params)
