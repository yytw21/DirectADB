"""GitHub Releases 自动检查更新模块。"""

from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass
from typing import Optional, Tuple

GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/yytw21/DirectADB/releases/latest"
GITHUB_RELEASES_PAGE = "https://github.com/yytw21/DirectADB/releases"


@dataclass
class ReleaseInfo:
    tag: str
    title: str
    notes: str
    html_url: str
    exe_url: str
    apk_url: str


def parse_version_tuple(ver: str) -> Tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", ver)]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    a = parse_version_tuple(latest)
    b = parse_version_tuple(current)
    max_len = max(len(a), len(b))
    a = a + (0,) * (max_len - len(a))
    b = b + (0,) * (max_len - len(b))
    return a > b


def fetch_latest_release(timeout: float = 8.0) -> ReleaseInfo:
    req = urllib.request.Request(
        GITHUB_LATEST_RELEASE_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "DirectADB-Updater",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    tag = str(data.get("tag_name") or "").strip()
    title = str(data.get("name") or tag).strip()
    notes = str(data.get("body") or "").strip()
    html_url = str(data.get("html_url") or GITHUB_RELEASES_PAGE).strip()
    exe_url = ""
    apk_url = ""
    for asset in data.get("assets") or []:
        url = str(asset.get("browser_download_url") or "").strip()
        name = str(asset.get("name") or "").lower()
        if name.endswith(".exe") and not exe_url:
            exe_url = url
        elif name.endswith(".apk") and not apk_url:
            apk_url = url

    return ReleaseInfo(
        tag=tag,
        title=title,
        notes=notes,
        html_url=html_url,
        exe_url=exe_url,
        apk_url=apk_url,
    )
