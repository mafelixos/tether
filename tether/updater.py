"""Check GitHub for a newer Tether release."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Optional, Tuple

from . import VERSION

# Set this to your repository, for example "yourname/tether".
REPO = "mafelixos/tether"


def configured() -> bool:
    return "OWNER" not in REPO


def parse_version(text: str) -> Tuple[int, ...]:
    core = re.split(r"[-+]", text.strip().lstrip("vV"), maxsplit=1)[0]
    return tuple(int(number) for number in re.findall(r"\d+", core))


def is_newer(latest: str, current: str = VERSION) -> bool:
    a, b = parse_version(latest), parse_version(current)
    size = max(len(a), len(b), 3)
    a += (0,) * (size - len(a))
    b += (0,) * (size - len(b))
    return a > b


def latest_release(timeout: float = 5.0) -> Optional[Tuple[str, str]]:
    """Return (version tag, release page) or None when it can't be checked."""
    request = urllib.request.Request(
        "https://api.github.com/repos/%s/releases/latest" % REPO,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "tether/" + VERSION,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    tag, url = data.get("tag_name"), data.get("html_url")
    if not isinstance(tag, str) or not isinstance(url, str):
        return None
    return tag, url