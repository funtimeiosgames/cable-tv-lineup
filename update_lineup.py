#!/usr/bin/env python3
"""Refresh the 90s Cable TV show lists and publish them to a git repo.

Reads   shows.json      channels, their shows and the archive.org query for each
        overrides.json  uploads to block, and held uploads you have approved
Writes  channels/*.json one list per channel, which the app downloads
        manifest.json   version and checksum of every channel list
        pending.json    new uploads on "review" channels, waiting for approval
        status.json     when the last run finished and what it changed

Needs Python 3.9+, git and ffmpeg. No Python packages.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

SCHEMA = 1
USER_AGENT = "CableLineupUpdater/0.1 (personal TV guide; automated)"
VIDEO = {".ia.mp4": 0, "_512kb.mp4": 2, ".mp4": 1, ".m4v": 1}  # lower is preferred
AUDIO = {"_64kb.mp3": 1, ".mp3": 0}
CHANNEL_FIELDS = ("id", "number", "callSign", "name", "tagline", "category", "blockSlots", "colorHex")
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Titles are filtered by the search; these words in the rest of an upload's page mean it needs a person's look.
ADULT = re.compile(r"hentai|\bporn|\bxxx\b|\berotic\b|softcore|\bnudity\b|pink pineapple", re.I)
SILENCE_DB = -60.0       # loudest sample below this counts as silent
FINAL = ("silent", "too short")  # reasons that waiting a day won't change
MIN_SECONDS = 20         # same cut-off the app uses for bumpers
MAX_ITEMS = 30           # uploads per show; the app's own lists start with up to 16
MAX_FILES = 60           # episodes kept from one upload
SEARCH_OVERLAP_DAYS = 3  # look back a little so late-indexed uploads aren't missed
STRIKES_TO_DROP = 3      # failed checks, on different days, before a show is removed
TRIES_FOR_NEW = 3        # days to give a new upload that has no playable video yet
MAX_SHRINK = 0.10        # refuse to publish if more than this share would vanish
CHECKS_AT_ONCE = 4       # archive.org's own advice for automated tools
OUTAGE_LIMIT = 8         # failures in a row that mean archive.org itself is down


class Transient(Exception):
    """archive.org or the network is having trouble. Says nothing about the upload."""


class Outage(Exception):
    """Too many transient failures in a row; stop asking for today."""


def log(message):
    print(f"{dt.datetime.now():%H:%M:%S} {message}", flush=True)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path, value, compact=False):
    """Write in one step, so a crash never leaves half a file. Returns the bytes."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=None if compact else 1,
                       separators=(",", ":") if compact else None) + "\n").encode()
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, path)
    return data


# --- archive.org -----------------------------------------------------------

class Archive:
    def __init__(self, base, delay):
        self.adult = set()  # uploads whose page has adult words
        self.base = base.rstrip("/")
        self.delay = delay
        self.next_request = 0.0
        self.lock = threading.Lock()
        self.failures = 0

    def _open(self, url, headers=None, attempts=4):
        """GET with a pause between requests. HTTP 4xx is raised as HTTPError."""
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
        for attempt in range(attempts):
            with self.lock:  # requests start at least `delay` apart, however many checks are running
                start = max(time.monotonic(), self.next_request)
                self.next_request = start + self.delay
            time.sleep(max(0.0, start - time.monotonic()))
            wait = self.delay * 5 * 2 ** attempt
            try:
                response = urllib.request.urlopen(request, timeout=45)
                self.failures = 0
                return response
            except urllib.error.HTTPError as error:
                if error.code != 429 and error.code < 500:
                    self.failures = 0
                    raise
                retry_after = error.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = max(wait, min(int(retry_after), 600))
                problem = f"HTTP {error.code}"
            except OSError as error:
                problem = str(error)
            if attempt + 1 < attempts:
                time.sleep(wait)
        self.failures += 1
        if self.failures >= OUTAGE_LIMIT:
            raise Outage(problem)
        raise Transient(problem)

    def _json(self, url):
        try:
            with self._open(url) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise Transient(f"HTTP {error.code}") from error
        except (ValueError, OSError) as error:
            raise Transient(f"unreadable answer: {error}") from error

    def search(self, query, rows):
        params = [("q", query), ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "description"),
                  ("sort[]", "downloads desc"), ("rows", rows), ("page", 1), ("output", "json")]
        answer = self._json(f"{self.base}/advancedsearch.php?{urllib.parse.urlencode(params)}")
        # A rejected query comes back as HTTP 200 with an error and no "response".
        if "response" not in answer:
            raise Transient(f"search refused: {str(answer)[:120]}")
        found = []
        for doc in answer["response"]["docs"]:
            title = doc.get("title") or doc["identifier"]
            if isinstance(title, list):
                title = title[0]
            if IDENTIFIER.match(doc["identifier"]):
                item = {"i": doc["identifier"], "t": str(title)[:110]}
                summary = blurb(doc.get("description"))
                if summary:
                    item["s"] = summary
                found.append(item)
        return found

    def files(self, identifier, audio=False):
        """Playable files of an upload, or [] if it is gone, restricted or has none."""
        meta = self._json(f"{self.base}/metadata/{identifier}")
        if not meta.get("files") and not meta.get("is_dark") and (meta.get("servers_unavailable") or meta.get("error")):
            raise Transient("archive.org can't reach this upload right now")
        info = meta.get("metadata") or {}
        if ADULT.search(" ".join(str(info.get(field, "")) for field in ("title", "subject", "creator", "description"))):
            self.adult.add(identifier)
        collections = info.get("collection") or []
        if isinstance(collections, str):
            collections = [collections]
        restricted = str(info.get("access-restricted-item", "")).lower() == "true"
        if meta.get("is_dark") or restricted or {"stream_only", "tvarchive"} & {c.lower() for c in collections}:
            return []
        return pick_files(meta.get("files") or [], audio)

    def url(self, identifier, name):
        return f"{self.base}/download/{identifier}/{urllib.parse.quote(name)}"

    def serves(self, identifier, name):
        """True if archive.org really hands over the file."""
        try:
            with self._open(self.url(identifier, name), {"Range": "bytes=0-1"}) as response:
                return response.status in (200, 206)
        except urllib.error.HTTPError:
            return False


def seconds(raw):
    """archive.org writes a length as "1234.5" or "00:29:12"."""
    try:
        total = 0.0
        for part in str(raw).split(":"):
            total = total * 60 + float(part)
        return total
    except ValueError:
        return None


def blurb(text):
    """The start of an upload's description, for the guide's second line."""
    text = " ".join(text) if isinstance(text, list) else text or ""
    text = re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " ").replace("&amp;", "&")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 4:
        return None
    return text if len(text) <= 110 else text[:110].rsplit(" ", 1)[0] + "…"


def natural(name):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name.lower())]


def pick_files(files, audio=False):
    """One file per episode as [name, seconds] or [name, seconds, captions].

    Makes the same choice as the app's Tools/build_catalog.py. 0 seconds means unknown.
    """
    best, captions = {}, []
    ranks = AUDIO if audio else VIDEO
    for file in files:
        name = file.get("name", "")
        lower = name.lower()
        if ".thumbs/" in lower:
            continue
        if lower.endswith((".srt", ".vtt")):
            captions.append(name)
            continue
        suffix = next((s for s in ranks if lower.endswith(s)), None)
        if suffix is None:
            continue
        key = lower[:-len(suffix)]
        if key not in best or ranks[suffix] < best[key][0]:
            best[key] = (ranks[suffix], name, seconds(file.get("length")))
    picked = []
    for key, (_, name, length) in best.items():
        if length is not None and length < MIN_SECONDS:
            continue
        caption = next((c for c in captions if key == re.sub(
            r"([._-]en|[._]eng|\.english)$", "", os.path.splitext(c.lower())[0])), None)
        if caption is None and len(best) == 1 and captions:
            caption = captions[0]
        picked.append([name, round(length or 0, 1)] + ([caption] if caption else []))
    return sorted(picked, key=lambda file: natural(file[0]))


# --- sound check -----------------------------------------------------------

def loudest(url, length):
    """Peak volume in dB over three short samples, or None if nothing decodes."""
    peak = None
    starts = [length * share for share in (0.15, 0.5, 0.8)] if length else [30, 300]
    for start in starts:
        command = ["ffmpeg", "-nostdin", "-hide_banner", "-user_agent", USER_AGENT,
                   "-rw_timeout", "45000000", "-ss", f"{start:.1f}", "-i", url, "-t", "15",
                   "-map", "0:a:0?", "-map", "0:V:0?", "-af", "volumedetect", "-f", "null", "-"]
        try:
            result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=90)
        except subprocess.TimeoutExpired as error:
            raise Transient("sound check timed out") from error
        if result.returncode != 0:
            if re.search(r"Server returned 5|429|timed out|Connection|I/O error|Input/output", result.stderr):
                raise Transient("sound check lost the connection")
            continue
        match = re.search(r"max_volume: (-?[\d.]+|-inf) dB", result.stderr)
        volume = float(match.group(1)) if match else float("-inf")
        peak = volume if peak is None else max(peak, volume)
        if peak >= SILENCE_DB:
            break
    return peak


def inspect(archive, identifier, show):
    """Returns (files, None) for a good new upload or (None, reason) for a bad one."""
    files = archive.files(identifier, show.get("audio", False))
    if not files:
        return None, "no playable video"
    # Trailers and clips name the show too, so only full-length files count.
    files = [f for f in files if not f[1] or f[1] >= show.get("minSeconds", 0)][:MAX_FILES]
    if not files:
        return None, "too short"
    if not archive.serves(identifier, files[0][0]):
        return None, "won't download"
    # Two episodes stand in for a whole season; the app still skips silent files itself.
    reason = None
    for name, length in {f[0]: f[1] for f in (files[0], files[len(files) // 2])}.items():
        peak = loudest(archive.url(identifier, name), length)
        if peak is not None and (show.get("allowSilent") or peak >= SILENCE_DB):
            return files, None
        reason = "won't play" if peak is None else "silent"
    return None, reason


# --- one run ---------------------------------------------------------------

class Run:
    def __init__(self, repo, state_path, archive, args, today):
        self.repo, self.state_path = Path(repo), Path(state_path)
        self.archive, self.args, self.today = archive, args, today
        self.config = read_json(self.repo / "shows.json", None)
        if not self.config:
            sys.exit(f"No shows.json in {self.repo}")
        overrides = read_json(self.repo / "overrides.json", {})
        self.blocked = set(overrides.get("block", []))
        self.approved = set(overrides.get("approve", []))
        self.state = read_json(state_path, {})
        for key in ("searches", "queue", "rejected", "checked", "strikes"):
            self.state.setdefault(key, {})
        self.deadline = time.monotonic() + args.max_minutes * 60
        self.pending = read_json(self.repo / "pending.json", {})
        self.shows, self.items = {}, {}
        for channel in self.config["channels"]:
            old = read_json(self.repo / "channels" / f"{channel['id']}.json", {"shows": []})
            published = {show["name"]: show["items"] for show in old["shows"]}
            for show in channel["shows"]:
                key = f"{channel['id']}/{show['name']}"
                if key in self.shows:
                    sys.exit(f"shows.json lists {key} twice")
                self.shows[key] = (channel, show)
                self.items[key] = list(published.get(show["name"], []))
        self.before = self.published_ids()
        self.search_errors = 0

    def published_ids(self):
        """Every (show, upload) in the lists on disk, including shows since removed."""
        found = set()
        for path in (self.repo / "channels").glob("*.json"):
            for show in read_json(path, {"shows": []})["shows"]:
                found.update((f"{path.stem}/{show['name']}", item["i"]) for item in show["items"])
        return found

    def out_of_time(self):
        return time.monotonic() > self.deadline

    def save_state(self):
        """Called only once the lists are safely saved, so a crashed run is simply repeated."""
        write_json(self.state_path, self.state)

    def go(self):
        self.apply_overrides()
        try:
            self.find_new()
            self.check_new()
            self.recheck_old()
        except Outage as error:
            log(f"archive.org looks down ({error}). Keeping what we have.")

    def apply_overrides(self):
        for key, items in self.items.items():
            self.items[key] = [i for i in items if i["i"] not in self.blocked]
        for key in list(self.pending):
            keep = []
            for item in self.pending[key]:
                if item["i"] in self.blocked or key not in self.shows:
                    continue
                if item["i"] in self.approved:
                    self.items[key].append(item)
                else:
                    keep.append(item)
            self.pending[key] = keep
            if not keep:
                del self.pending[key]

    def find_new(self):
        """Search the shows not searched for longest, asking only for recent uploads.

        A show with nothing yet, or whose search was edited, is searched in full.
        """
        searches, today = self.state["searches"], self.today.isoformat()
        skip = re.compile(self.config.get("skipTitles") or r"(?!)", re.I)
        due = [k for k in self.shows if searches.get(k, {}).get("date") != today]
        due.sort(key=lambda k: searches.get(k, {}).get("date", ""))
        for key in due[:self.args.max_searches]:
            if self.out_of_time():
                break
            query = self.shows[key][1]["query"]
            fingerprint = hashlib.sha256(query.encode()).hexdigest()[:16]
            last = searches.get(key)
            if last is None and self.items[key] and self.config.get("seededOn"):
                last = {"query": fingerprint, "date": self.config["seededOn"]}
            if last and last["query"] == fingerprint:
                since = dt.date.fromisoformat(last["date"]) - dt.timedelta(days=SEARCH_OVERLAP_DAYS)
                query += f" AND publicdate:[{since} TO 9999-12-31]"
            try:
                found = self.archive.search(query, MAX_ITEMS)
            except Transient as error:
                self.search_errors += 1
                log(f"search failed for {key}: {error}")
                continue
            queue = self.state["queue"].setdefault(key, [])
            known = {i["i"] for i in self.items[key] + self.pending.get(key, []) + queue}
            fresh = [i for i in found if i["i"] not in known | self.blocked
                     and f"{key} {i['i']}" not in self.state["rejected"] and not skip.search(i["t"])]
            queue.extend(fresh)
            if fresh:
                log(f"{key}: {len(fresh)} to check")
            searches[key] = {"query": fingerprint, "date": today}

    def check_new(self):
        """Take one upload from each show in turn, so no show waits for a long one."""
        queues = self.state["queue"]
        for key in [k for k in queues if k not in self.shows]:
            del queues[key]
        checks = 0
        today = self.today.isoformat()
        waiting = {key: [i for i in queue if i.get("tried") != today] for key, queue in queues.items()}
        waiting = {key: queue for key, queue in waiting.items() if queue}
        running, outage = {}, None
        with ThreadPoolExecutor(CHECKS_AT_ONCE) as pool:
            while True:
                busy = {key for key, _ in running.values()}
                for key in [k for k in waiting if k not in busy]:
                    if outage or len(running) >= CHECKS_AT_ONCE or checks >= self.args.max_checks or self.out_of_time():
                        break
                    item, *rest = waiting.pop(key)
                    if rest:
                        waiting[key] = rest  # to the back of the line
                    if len(self.items[key]) + len(self.pending.get(key, [])) >= MAX_ITEMS:
                        queues[key].remove(item)
                        continue
                    checks += 1
                    running[pool.submit(inspect, self.archive, item["i"], self.shows[key][1])] = key, item
                if not running:
                    if outage:
                        raise outage
                    if not waiting or checks >= self.args.max_checks or self.out_of_time():
                        return
                    continue
                for check in wait(running, return_when=FIRST_COMPLETED).done:
                    key, item = running.pop(check)
                    try:
                        self.settle(key, item, *check.result())
                    except Transient as error:
                        item["tried"] = today
                        log(f"{item['i']}: {error}; trying again another day")
                    except Outage as error:
                        outage = error

    def settle(self, key, item, files, reason):
        """File one checked upload under the lineup, the approval list or the rejects."""
        name, today = item["i"], self.today.isoformat()
        self.state["queue"][key].remove(item)
        if reason:
            # A fresh upload may still be converting on archive.org, so look again on later days.
            tries = item.get("tries", 0) + 1
            if reason not in FINAL and tries < TRIES_FOR_NEW:
                self.state["queue"][key].append({**item, "tries": tries, "tried": today})
            else:
                self.state["rejected"][f"{key} {name}"] = reason
            log(f"{name}: skipped, {reason}")
            return
        entry = {field: item[field] for field in ("i", "t", "s") if field in item}
        entry["f"] = files
        self.state["checked"][name] = today
        adult = name in self.archive.adult
        if (adult or self.shows[key][0].get("review")) and name not in self.approved:
            self.pending.setdefault(key, []).append(entry)
            log(f"{name}: {'may be adult' if adult else 'good'}, waiting for approval on {key}")
        else:
            self.items[key].append(entry)
            log(f"{name}: added to {key}")

    def alive(self, name, key, item):
        """One surviving episode is enough; the app itself skips a missing file."""
        available = {f[0] for f in self.archive.files(name, self.shows[key][1].get("audio", False))}
        kept = [f[0] for f in item["f"] if f[0] in available]
        return bool(kept) and self.archive.serves(name, kept[0])

    def recheck_old(self):
        """Look again at the uploads checked longest ago, and drop the dead ones."""
        checked, strikes = self.state["checked"], self.state["strikes"]
        places = {}
        for key, items in self.items.items():
            for item in items:
                places.setdefault(item["i"], []).append((key, item))
        waiting = {i["i"] for items in self.pending.values() for i in items}
        for name in set(checked) - set(places) - waiting:
            del checked[name]
        for name in set(strikes) - set(places):
            del strikes[name]
        today = self.today.isoformat()
        due = sorted((n for n in places if checked.get(n, "") < today),
                     key=lambda n: (n not in strikes, checked.get(n, ""), n))
        for name in due[:self.args.max_rechecks]:
            if self.out_of_time():
                break
            try:
                dead = not self.alive(name, *places[name][0])
                if dead:
                    # archive.org sometimes gives an incomplete answer, so ask twice.
                    time.sleep(self.archive.delay * 20)
                    dead = not self.alive(name, *places[name][0])
            except Transient:
                continue
            checked[name] = today
            if not dead:
                strikes.pop(name, None)
                continue
            strikes[name] = strikes.get(name, 0) + 1
            log(f"{name}: gone ({strikes[name]} of {STRIKES_TO_DROP})")
            if strikes[name] >= STRIKES_TO_DROP:
                for key, item in places[name]:
                    self.items[key].remove(item)
                    self.state["rejected"][f"{key} {name}"] = "gone"
                del strikes[name]

    # --- writing ---

    def write(self):
        """Write the lists. Returns a summary, or exits if the result looks wrong."""
        after = {(key, i["i"]) for key, items in self.items.items() for i in items}
        added, removed = after - self.before, self.before - after
        if self.before and len(removed) / len(self.before) > MAX_SHRINK and not self.args.force:
            sys.exit(f"Refusing to publish: {len(removed)} of {len(self.before)} entries would vanish. "
                     "Run again with --force if that is what you want.")
        entries = {}
        for channel in self.config["channels"]:
            shows = [{"name": s["name"], "items": self.items[f"{channel['id']}/{s['name']}"]}
                     for s in channel["shows"] if self.items[f"{channel['id']}/{s['name']}"]]
            # Same layout as a channel in the app's own Catalog.json, so the app can read both.
            info = {field: channel[field] for field in CHANNEL_FIELDS if field in channel}
            path = f"channels/{channel['id']}.json"
            data = write_json(self.repo / path, {**info, "shows": shows}, compact=True)
            entries[channel["id"]] = {"path": path, "bytes": len(data),
                                      "sha256": hashlib.sha256(data).hexdigest()}
        for path in (self.repo / "channels").glob("*.json"):
            if path.stem not in entries:
                path.unlink()
        # The version only changes when a list does, so most days the app downloads one small file.
        version = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()[:16]
        write_json(self.repo / "manifest.json", {"schema": SCHEMA, "version": version, "channels": entries})
        write_json(self.repo / "pending.json", self.pending)
        today = self.today.isoformat()
        summary = {
            "finished": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "added": len(added), "removed": len(removed), "total": len(after),
            "awaitingApproval": sum(map(len, self.pending.values())),
            "stillToCheck": sum(map(len, self.state["queue"].values())),
            "failedSearches": self.search_errors,
            "searchesLeft": sum(self.state["searches"].get(k, {}).get("date") != today for k in self.shows),
            "checksLeft": sum(i.get("tried") != today for q in self.state["queue"].values() for i in q),
        }
        write_json(self.repo / "status.json", summary)
        return summary


# --- git -------------------------------------------------------------------

OUTPUTS = ["channels", "manifest.json", "pending.json", "status.json"]


def git(repo, *args, check=True):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        sys.exit(f"git {args[0]} failed: {result.stderr.strip()}")
    return result


def sync(repo):
    """Start from what is on GitHub. Leftovers of a run that crashed are discarded."""
    if git(repo, "status", "--porcelain", "shows.json", "overrides.json").stdout.strip():
        sys.exit("shows.json or overrides.json has unsaved edits. Commit them first.")
    git(repo, "checkout", "--", ".")
    git(repo, "clean", "-fdq", "--", "channels")
    git(repo, "pull", "--rebase", "--quiet")


def commit(repo, summary):
    git(repo, "add", "-A", "--", *OUTPUTS)
    if git(repo, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return
    message = f"Lineup: +{summary['added']} -{summary['removed']} ({summary['total']} uploads)"
    git(repo, "commit", "--quiet", "-m", message)


def push(repo):
    if git(repo, "push", "--quiet", check=False).returncode != 0:
        # Someone edited shows.json on GitHub meanwhile: go on top of that and try once more.
        git(repo, "pull", "--rebase", "--quiet")
        git(repo, "push", "--quiet")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("repo", type=Path, help="checkout of the lineup repo")
    parser.add_argument("--state", type=Path, help="where to remember past checks (default: ~/.cable-lineup)")
    parser.add_argument("--no-push", action="store_true", help="write the files but leave git alone")
    parser.add_argument("--force", action="store_true", help="publish even if many uploads vanish")
    parser.add_argument("--max-searches", type=int, default=500, help="shows to search per run")
    parser.add_argument("--max-checks", type=int, default=400, help="new uploads to check per run")
    parser.add_argument("--max-rechecks", type=int, default=300, help="old uploads to look at again per run")
    parser.add_argument("--max-minutes", type=float, default=150, help="stop starting new work after this")
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    parser.add_argument("--archive", default="https://archive.org", help=argparse.SUPPRESS)
    parser.add_argument("--today", type=dt.date.fromisoformat, default=dt.date.today(), help=argparse.SUPPRESS)
    args = parser.parse_args()

    for tool in ("ffmpeg", "git"):
        if not shutil.which(tool):
            sys.exit(f"{tool} is not installed")
    state_dir = args.state or Path.home() / ".cable-lineup"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = open(state_dir / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Another run is still going")

    if not args.no_push:
        sync(args.repo)
    run = Run(args.repo, state_dir / "state.json", Archive(args.archive, args.delay), args, args.today)
    run.go()
    summary = run.write()
    log(json.dumps(summary))
    if not args.no_push:
        commit(args.repo, summary)
    run.save_state()
    if not args.no_push:
        push(args.repo)


if __name__ == "__main__":
    main()
