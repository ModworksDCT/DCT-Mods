"""Checks sources.json and the newest release of every community mod listed there.

Usage: python tools/check_sources.py [sources.json] [--base old-sources.json] [--report report.md]
With --base, entries and mods of the old list must still be there. Pull requests are checked this way.
With --report, the result is also written as Markdown, with details of every new or changed entry.
Set GITHUB_TOKEN to avoid GitHub's limit of 60 requests per hour. Mod code is only read, never run.
"""
import argparse
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_ZIP = 64 * 1024 * 1024
# MajinBarx's own GitHub accounts. A repo keeps its name when it moves from one to the other.
OWN_OWNERS = ("majinbarx", "modworksdct")
MAX_UNPACKED = 256 * 1024 * 1024
MAX_TEXT = 4 * 1024 * 1024
# Not forbidden, but worth a look before a project is approved.
LOOK = re.compile(r"os\.(?:execute|remove|rename|getenv)|io\.popen|package\.loadlib|loadstring|\bload\s*\(|"
                  r"require\W{0,4}socket|https?://|string\.dump|\\x[0-9a-fA-F]{2}\\x")
PROGRAMS = (".exe", ".msi", ".scr", ".lnk", ".com", ".pak")
# DLLs: only directly in <mod>/dll/, loaded by DCT ModKit 0.5.0 and newer. Every one is listed for the review,
# because nobody can read a DLL: its source code must be in the mod's repo.
# Scripts. <mod>/tools/: helpers to build or pack the mod; the launcher does not install this folder.
# <mod>/scripts/: installed, the mod may start them in game. Both are listed for the review, everywhere else they are refused.
SCRIPTS = (".bat", ".cmd", ".ps1", ".vbs", ".js")

errors, notes, rows = [], [], []
# Details of every checked mod for the review report, keyed by (same_repo(repo), mod id in lower case).
checked = {}
MAX_LISTED = 200


def plain(text):
    """Text from other projects, made harmless for the report and for GitHub's log commands."""
    return re.sub(r"[^\w .,:;/+()#=\x22'-]", "?", str(text))[:200]


def code(text):
    """Text from other projects as inline code: no links, no mentions, no Markdown. plain() removes backticks."""
    return "`" + plain(text) + "`"


def lax(text):
    """The ModKit accepts // comments and trailing commas."""
    text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    return json.loads(re.sub(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])', lambda m: m.group(1) or "", text))


def get(url, limit, api=False):
    headers = {"User-Agent": "DCT-Mods-check"}
    if api and os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"is larger than {limit // 1048576} MB")
    return data


def newest(releases, mod):
    """Same choice as in the launcher: finished versions before pre-releases, then the highest version."""
    found = []
    for r in releases:
        m = re.fullmatch(re.escape(mod) + r"-v(\d+(?:\.\d+)*)", r["tag_name"])
        if m and not r["draft"]:
            found.append((not r["prerelease"], [int(x) for x in m[1].split(".")], m[1], r))
    return max(found, key=lambda x: x[:2])[2:] if found else None


def version_tuple(text):
    """'0.5.0' -> (0, 5, 0); anything unreadable counts as (0,)."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)*)\s*", text) if isinstance(text, str) else None
    return tuple(int(x) for x in m[1].split(".")) if m else (0,)


def check_zip(data, mod, version, author, detail=None):
    """Returns (problems, remarks) for one mod ZIP. Fills detail with its files, DLLs, scripts and code to look at."""
    bad, look = [], []
    detail = {} if detail is None else detail
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        files = [i for i in z.infolist() if not i.is_dir()]
        detail["files"] = [i.filename for i in files]
        for key in ("dlls", "tools", "scripts", "hits"):
            detail[key] = []
        if sum(i.file_size for i in files) > MAX_UNPACKED:
            return ["is too large when unpacked"], look
        for i in files:
            parts = i.filename.split("/")
            if ".." in parts or i.filename.startswith("/") or re.search(r'[\\:*?"<>|]', i.filename):
                bad.append(f"has an unsafe file path: {i.filename}")
        manifests = [i for i in files if i.filename.split("/")[-1] == "mod.json" and i.filename.count("/") <= 2]
        if len(manifests) != 1:
            return bad + [f"must contain exactly one mod.json, found {len(manifests)}"], look
        if manifests[0].filename != f"{mod}/mod.json":
            bad.append(f"must hold the mod in the folder {mod}/ (found {manifests[0].filename})")
        if manifests[0].file_size > MAX_TEXT:
            return bad + ["has a mod.json that is too large"], look
        try:
            info = lax(z.read(manifests[0]).decode("utf-8-sig"))
            assert isinstance(info, dict)
        except (ValueError, AssertionError):
            return bad + ["has a mod.json that is not valid JSON"], look
        if info.get("id") != mod:
            bad.append(f"has the id {info.get('id')} in mod.json instead of {mod}")
        if info.get("version") != version:
            bad.append(f"has version {info.get('version')} in mod.json, but the release is v{version}")
        for key in ("name", "description", "min_modkit"):
            if not isinstance(info.get(key), str) or not info[key].strip():
                bad.append(f'needs "{key}" in mod.json')
        if info.get("author") != author:
            look.append(f"author in mod.json is {info.get('author')}")

        names = [i.filename.lower() for i in files]
        if any("/patches/" in n and n.endswith(".json") for n in names):
            look.append("changes game code (players must allow it)")
        if any(n.endswith(".lua") for n in names):
            look.append("runs Lua code")
        dlls = [i.filename for i in files if i.filename.lower().endswith(".dll")]
        if dlls and version_tuple(info.get("min_modkit")) < (0, 5, 0):
            bad.append('has DLLs, so it needs "min_modkit": "0.5.0" or higher in mod.json')
        for i in files:
            name = i.filename.lower()
            if name.endswith(".dll"):
                detail["dlls"].append(i.filename)
                if name.isascii() and re.fullmatch(re.escape(mod.lower()) + r"/dll/[^/\s]+\.dll", name):
                    look.append(f"has a DLL, check its source code in the repo and that the release was built from it: {i.filename}")
                else:
                    bad.append(f"contains a DLL outside {mod}/dll/ (no subfolders, ASCII names only): {i.filename}")
            elif name.endswith(PROGRAMS):
                bad.append(f"contains a program or game file: {i.filename}")
            elif name.endswith(SCRIPTS):
                if name.startswith(f"{mod.lower()}/tools/"):
                    look.append(f"has a helper script, look at it: {i.filename}")
                    detail["tools"].append(i.filename)
                elif name.startswith(f"{mod.lower()}/scripts/"):
                    look.append(f"has a script that can run on the player's PC, read all of it: {i.filename}")
                    detail["scripts"].append(i.filename)
                else:
                    bad.append(f"contains a script outside {mod}/tools/ and {mod}/scripts/: {i.filename}")
            elif i.filename.lower().endswith(".lua"):
                if i.file_size > MAX_TEXT:
                    bad.append(f"contains a very large Lua file: {i.filename}")
                    continue
                code = z.read(i)
                if code.startswith(b"\x1bLua"):
                    bad.append(f"contains compiled Lua, which nobody can review: {i.filename}")
                    continue
                for n, line in enumerate(code.decode("utf-8", "replace").split("\n"), 1):
                    if hit := LOOK.search(line):
                        look.append(f"look at {i.filename} line {n}: {hit[0]}")
                        detail["hits"].append((i.filename, n, hit[0], line.strip()))
    return bad, look


def same_repo(repo):
    """One key for a repo, whichever of the own accounts holds it."""
    owner, _, name = repo.lower().partition("/")
    return (OWN_OWNERS[0] if owner in OWN_OWNERS else owner) + "/" + name


def entries(file):
    """Entries of a sources.json by repo key: (repo, author, mods)."""
    found = {}
    for s in json.loads(Path(file).read_text(encoding="utf-8")):
        if isinstance(s, dict) and isinstance(s.get("repo"), str) and isinstance(s.get("mods"), list):
            found.setdefault(same_repo(s["repo"]), (s["repo"], s.get("author"), [m for m in s["mods"] if isinstance(m, str)]))
    return found


def changed_entries(path, base):
    """Repo keys that are new in the list or whose author or mods changed."""
    try:
        old, new = entries(base), entries(path)
    except (OSError, ValueError, TypeError):
        return set()
    return {k for k, v in new.items() if k not in old or old[k][1:] != v[1:] or old[k][0] != v[0]}


def check_kept(path, base):
    """Other modders' entries must survive a pull request. Wanted removals are up to MajinBarx."""
    try:
        old, new = entries(base), entries(path)
    except (OSError, ValueError, TypeError) as e:
        errors.append(f"The list could not be compared with the one before. {e}")
        return
    for key, (repo, author, mods) in old.items():
        if key not in new:
            errors.append(f"The existing entry {repo} was removed. Please keep it and add yours below it.")
            continue
        have = {m.lower() for m in new[key][2]}
        if gone := [m for m in mods if m.lower() not in have]:
            errors.append(f"{repo}: existing mods were removed: {', '.join(gone)}. Please keep them.")
        if new[key][1] != author:
            errors.append(f"{repo}: the author was changed from {author} to {new[key][1]}.")


def main(path):
    try:
        sources = json.loads(Path(path).read_text(encoding="utf-8"))
        assert isinstance(sources, list)
    except (ValueError, AssertionError) as e:
        errors.append(f"sources.json is not a valid JSON list. {e}")
        return
    own = {p.parent.name.lower() for p in ROOT.glob("*/mod.json")} | {"dctmodkit", "ue4ss", "areaextension"}
    repos, ids = set(), {}
    for n, s in enumerate(sources, 1):
        repo = s.get("repo") if isinstance(s, dict) else None
        if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo) or not repo.split("/")[1].strip("."):
            errors.append(f'Entry {n}: "repo" must look like "name/repository".')
            continue
        mods, author = s.get("mods"), s.get("author")
        if set(s) - {"repo", "author", "mods"}:
            errors.append(f'{repo}: only "repo", "author" and "mods" are allowed.')
        if not isinstance(author, str) or not 0 < len(author.strip()) <= 40:
            errors.append(f'{repo}: "author" must be a name with up to 40 characters.')
        elif author.strip().lower() == "majinbarx" and repo.split("/")[0].lower() not in OWN_OWNERS:
            errors.append(f"{repo}: this author name is taken.")
        if same_repo(repo) in repos:
            errors.append(f"{repo} is listed twice.")
        repos.add(same_repo(repo))
        if not isinstance(mods, list) or not mods or not all(isinstance(m, str) and re.fullmatch(r"[A-Za-z0-9_-]+", m) for m in mods):
            errors.append(f'{repo}: "mods" must list at least one mod id.')
            continue
        try:
            info = json.loads(get(f"https://api.github.com/repos/{repo}", MAX_ZIP, True))
            releases = json.loads(get(f"https://api.github.com/repos/{repo}/releases?per_page=100", MAX_ZIP, True))
        except (OSError, ValueError) as e:
            errors.append(f"{repo} could not be read from GitHub: {e}")
            continue
        if info["full_name"].lower() != repo.lower():
            errors.append(f"{repo} was renamed to {info['full_name']}. Use the new name.")
            continue
        if not info.get("license"):
            notes.append(f"{repo}: GitHub finds no license.")
        for mod in mods:
            if mod.lower() in own:
                errors.append(f"{repo}: the id {mod} belongs to DCT-Mods.")
                continue
            if mod.lower() in ids:
                errors.append(f"{repo}: the id {mod} is already used by {ids[mod.lower()]}.")
                continue
            ids[mod.lower()] = repo
            check_mod(repo, releases, mod, author)


def check_mod(repo, releases, mod, author):
    where = f"{repo}, {mod}"
    if not (found := newest(releases, mod)):
        errors.append(f"{where}: no release with a tag like {mod}-v1.0.0.")
        return
    version, release = found
    name = f"{mod}-v{version}.zip"
    detail = checked.setdefault((same_repo(repo), mod.lower()), {"repo": repo, "mod": mod})
    detail.update(tag=release["tag_name"], prerelease=release["prerelease"], zip=name)
    asset = next((a for a in release["assets"] if a["name"] == name), None)
    if not asset:
        errors.append(f"{where}: the release {release['tag_name']} has no file {name}.")
        return
    if not (asset.get("digest") or "").startswith("sha256:"):
        errors.append(f"{where}: GitHub shows no checksum for {name}. Upload the file again.")
        return
    try:
        data = get(asset["browser_download_url"], MAX_ZIP)
        if hashlib.sha256(data).hexdigest() != asset["digest"][7:].lower():
            raise ValueError("does not match its checksum")
        detail.update(size=len(data), sha256=asset["digest"][7:].lower())
        bad, look = check_zip(data, mod, version, author, detail)
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as e:
        bad, look = [f"can't be checked: {e}"], []
    detail["problems"] = bad
    errors.extend(f"{where}: {name} {b}." for b in bad)
    notes.extend(f"{where}: {x}." for x in look)
    rows.append(f"| {plain(mod)} | {version} | {plain(repo)} | {'problems' if bad else 'ok'} |")


def listing(title, items):
    if not items:
        return [f"- {title}: none"]
    shown = [f"  - {code(x)}" for x in items[:MAX_LISTED]]
    more = [f"  - and {len(items) - MAX_LISTED} more"] if len(items) > MAX_LISTED else []
    return [f"- {title} ({len(items)}):", *shown, *more]


def review_section(changed):
    """Details of the new or changed entries, for the pull request comment."""
    out = ["## New or changed entries", ""]
    if not changed:
        return out + ["No entry was added or changed.", ""]
    for key in sorted(changed):
        mods = [d for (k, _), d in sorted(checked.items()) if k == key]
        if not mods:
            out += [f"### {code(key)}", "", "No mod of this entry could be checked, see above.", ""]
            continue
        for d in mods:
            out += [f"### {code(d['repo'])}: {code(d['mod'])}", ""]
            if "tag" not in d:
                out += ["No release found.", ""]
                continue
            # Repo and tag passed strict patterns above, so the link is safe to build.
            link = f"https://github.com/{d['repo']}/releases/tag/{d['tag']}"
            kind = "pre-release" if d.get("prerelease") else "release"
            out.append(f"- {kind.capitalize()}: [{d['tag']}]({link})")
            if "sha256" in d:
                out.append(f"- File: {code(d['zip'])}, {d['size'] // 1024} KB, sha256 {code(d['sha256'])}")
            if d.get("problems"):
                out += listing("**Problems**", d["problems"])
            out += listing("DLLs (source code must be in the repo)", d.get("dlls", []))
            out += listing("Helper scripts in tools/ (not installed)", d.get("tools", []))
            out += listing("Scripts in scripts/ (installed, can run on the player's PC)", d.get("scripts", []))
            hits = d.get("hits", [])
            if hits:
                out += ["", f"Code to look at ({len(hits)}):", "", "| File | Line | Match | Code |", "|---|---|---|---|"]
                out += [f"| {code(f)} | {n} | {code(h)} | {code(c[:120])} |" for f, n, h, c in hits[:MAX_LISTED]]
                if len(hits) > MAX_LISTED:
                    out.append(f"\nand {len(hits) - MAX_LISTED} more")
            else:
                out.append("- Code to look at: none")
            files = d.get("files", [])
            if files:
                shown = "\n".join(plain(f) for f in files[:MAX_LISTED])
                more = f"\nand {len(files) - MAX_LISTED} more" if len(files) > MAX_LISTED else ""
                out += ["", f"<details><summary>All files ({len(files)})</summary>", "", "```text", shown + more, "```", "", "</details>"]
            out.append("")
    return out


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("sources", nargs="?", default=ROOT / "sources.json")
    args.add_argument("--base")
    args.add_argument("--report", help="also write the result as Markdown to this file")
    args = args.parse_args()
    main(args.sources)
    if args.base:
        check_kept(args.sources, args.base)
    out = ["## Community mods", ""]
    out += ["| Mod | Version | Repo | Result |", "|---|---|---|---|", *rows, ""] if rows else ["No community mods were checked.", ""]
    for title, items in (("Must be fixed", errors), ("For the review", notes)):
        if items:
            out += [f"### {title}", "", *("- " + plain(i) for i in items), ""]
    report = "\n".join(out)
    print(report)
    if args.report:
        result = ["**Result:** " + (f"{len(errors)} problem(s) must be fixed." if errors else "no problems found."), ""]
        extra = review_section(changed_entries(args.sources, args.base)) if args.base else []
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text("\n".join(result + out + extra), encoding="utf-8")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            f.write(report)
    sys.exit(1 if errors else 0)
