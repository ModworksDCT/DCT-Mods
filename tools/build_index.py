"""Collects the release lists of all projects in the launcher into one file, index.json.

Usage: python tools/build_index.py [--out index.json]
GitHub allows 60 API requests per hour without a login, and the launcher needs one per project. It loads this file
instead, which doesn't count, and checks every entry exactly like an answer from GitHub. A project that is missing
here is asked for directly, so one that can't be loaded is left out instead of keeping old data.
The mods in the game's Steam Workshop are listed too. Without an answer from Steam that list is left out.
Set GITHUB_TOKEN to avoid the limit here too. Releases are only listed, never downloaded.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Always in the launcher, not in sources.json. Without these there is no index.
OWN = ["ModworksDCT/DCT-Mods", "ModworksDCT/DCTModKit", "ModworksDCT/DCT-Launcher"]
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
# Only what the launcher reads (Releases.Parse), under GitHub's own names.
RELEASE = ("tag_name", "name", "draft", "prerelease", "published_at", "html_url", "body")
ASSET = ("name", "size", "digest", "download_count", "browser_download_url")
MAX_ANSWER = 32 * 1024 * 1024
WORKSHOP = "https://steamcommunity.com/workshop/browse/?appid=5458740&browsesort=mostrecent&section=readytouseitems&numperpage=30&p="
# The launcher's fonts have no emoji.
EMOJI = re.compile("[\u2190-\u21ff\u2300-\u27bf\u2b00-\u2bff\ufe0f\u200d\U0001f000-\U0001faff]")


def load(repo):
    """The same request as in the launcher. Tries again after a short wait if GitHub has a problem."""
    headers = {"User-Agent": "DCT-Mods-index", "Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    request = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases?per_page=100", headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as r:
                return json.loads(r.read(MAX_ANSWER))
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2:
                raise
        except OSError:
            if attempt == 2:
                raise
        time.sleep(2 + 3 * attempt)


def find(data, key):
    """The first object with this key. Steam's pages carry their data as JSON in strings inside JSON."""
    if isinstance(data, str) and key in data and data[:1] in "{[":
        data = json.loads(data)
    if isinstance(data, dict):
        if key in data:
            return data
        data = list(data.values())
    if isinstance(data, list):
        return next((f for f in (find(x, key) for x in data) if f), None)
    return None


def workshop_page(html):
    """How many pages there are, and the mods on this one."""
    data = re.search(r'<script [^>]*id="valve-ssr-data"[^>]*>(.*?)</script>', html, re.S)
    page = data and find(data[1], "creator_player_link_details")
    if not page:
        raise ValueError("the page has no list of mods")
    names = {p["public_data"]["steamid"]: p["public_data"]["persona_name"] for p in page["creator_player_link_details"]}

    def text(x):
        return " ".join(EMOJI.sub("", x or "").split())

    return page["total_pages"], [{
        "id": m["publishedfileid"], "title": text(m["title"]), "author": text(names.get(m["creator"])), "summary": text(m["short_description"]),
        "subscribers": m["subscriptions"], "updated": m["time_updated"]} for m in page["results"] if not m["banned"]]


def workshop():
    mods, page, pages = {}, 1, 1
    while page <= min(pages, 100):
        with urllib.request.urlopen(urllib.request.Request(WORKSHOP + str(page), headers={"User-Agent": "DCT-Mods-index"}), timeout=30) as r:
            pages, found = workshop_page(r.read(MAX_ANSWER).decode("utf-8"))
        mods.update((m["id"], m) for m in found)
        page += 1
        time.sleep(1)
    return list(mods.values())


def trim(releases):
    return [{**{k: r.get(k) for k in RELEASE}, "assets": [{k: a.get(k) for k in ASSET} for a in r["assets"]]}
            for r in releases if not r["draft"]]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="index.json")
    args = parser.parse_args()
    listed = [e["repo"] for e in json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))]
    repos, left_out = {}, []
    for repo in OWN + listed:
        if not REPO.fullmatch(repo) or repo in repos:
            continue
        try:
            # MajinBarx's mods are no longer offered. The empty list must stay: a missing project is asked for directly.
            repos[repo] = [] if repo == "ModworksDCT/DCT-Mods" else trim(load(repo))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            if repo in OWN:
                sys.exit(f"{repo} can't be loaded, so there is no new index: {e}")
            left_out.append(repo)
            print(f"left out: {repo}: {e}")
    index = {"time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "repos": repos}
    try:
        index["workshop"] = workshop()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"left out: Steam Workshop: {e}")
    text = json.dumps(index, ensure_ascii=False, separators=(",", ":"))
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(repos)} projects, {sum(map(len, repos.values()))} releases, {len(text.encode()) // 1024} KB, {len(left_out)} left out, {len(index.get('workshop', []))} Workshop mods")


if __name__ == "__main__":
    main()
