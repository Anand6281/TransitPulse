"""This copy's version, and the check for a newer one on GitHub.

To release an update: raise VERSION, then push. Copies people run themselves notice within a day.
"""
import re
import threading
import time

import requests

VERSION = "1.0.0"
REPO = "Anand6281/TransitPulse"  # GitHub name and repository; empty turns the check off
BRANCH = "main"
CHECK_EVERY = 12 * 3600

_found = {"at": 0.0, "newer": None}
_lock = threading.Lock()


def number(text):
    return tuple(int(part) for part in text.split("."))


def check():
    try:
        reply = requests.get(f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/version.py", timeout=10)
        reply.raise_for_status()
        latest = re.search(r'^VERSION = "(\d{1,4}\.\d{1,4}\.\d{1,4})"', reply.text[:5000], re.M)
        if latest:
            _found["newer"] = latest[1] if number(latest[1]) > number(VERSION) else None
    except requests.RequestException:
        pass  # offline, or GitHub is down: try again at the next check


def newer():
    """What to tell the user when a newer version exists, else None. Never waits for GitHub."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", REPO):
        return None
    with _lock:
        if time.time() - _found["at"] > CHECK_EVERY:
            _found["at"] = time.time()
            threading.Thread(target=check, daemon=True).start()
    if not _found["newer"]:
        return None
    return {"latest": _found["newer"], "yours": VERSION, "url": f"https://github.com/{REPO}"}
