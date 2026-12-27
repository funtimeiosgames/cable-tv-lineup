#!/usr/bin/env python3
"""Copy the app's current lineup into the lineup repo.

    python3 export_lineup.py "/path/to/90s Cable TV" /path/to/cable-tv-lineup

Turns the app's Tools/lineup.txt into shows.json, using the app's own search rules, and
puts the uploads already in the app's Catalog.json into channels/ as the starting point.
Run it again after changing lineup.txt. Uploads the updater has found since are kept.
"""
import datetime as dt
import importlib.util
import sys
from pathlib import Path

from update_lineup import CHANNEL_FIELDS, read_json, write_json

QUIET = ("silent", "yule", "fireplace")  # the app lets these shows be silent too
KIDS = {"x-isrkids", "x-kidads"}         # kids channels filed under another category


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    app, repo = Path(sys.argv[1]), Path(sys.argv[2])
    spec = importlib.util.spec_from_file_location("build_catalog", app / "Tools/build_catalog.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    catalog_path = app / "CableTV/Resources/Catalog.json"
    catalog = {c["id"]: c for c in read_json(catalog_path, None)["channels"]}

    channels = []
    for channel in builder.parse():
        shows = []
        for show in channel["shows"]:
            entry = {"name": show["name"], "query": builder.query(show),
                     "minSeconds": 0 if "clips" in show["flags"] else 480}
            if "audio" in show["flags"]:
                entry["audio"] = True
            if any(word in show["name"].lower() for word in QUIET):
                entry["allowSilent"] = True
            shows.append(entry)
        info = {field: channel[field] for field in CHANNEL_FIELDS}
        if channel["category"] == "Kids" or channel["id"] in KIDS:
            info["review"] = True
        channels.append({**info, "shows": shows})

        path = repo / "channels" / f"{channel['id']}.json"
        current = {s["name"]: s["items"] for s in read_json(path, {"shows": []})["shows"]}
        for show in catalog.get(channel["id"], {"shows": []})["shows"]:
            current.setdefault(show["name"], show["items"])
        kept = [{"name": s["name"], "items": current[s["name"]]} for s in shows if current.get(s["name"])]
        write_json(path, {**{field: channel[field] for field in CHANNEL_FIELDS}, "shows": kept}, compact=True)

    # The app's lists cover everything up to about this day, so the first search starts here.
    # build_catalog.py reuses search answers for a week, hence the seven days.
    built = dt.date.fromtimestamp(catalog_path.stat().st_mtime) - dt.timedelta(days=7)
    old = read_json(repo / "shows.json", {})
    write_json(repo / "shows.json", {"seededOn": old.get("seededOn", built.isoformat()),
                                     "skipTitles": builder.SKIP.pattern, "channels": channels})
    if not (repo / "overrides.json").exists():
        write_json(repo / "overrides.json", {"approve": [], "block": []})
    print(f"{len(channels)} channels, {sum(len(c['shows']) for c in channels)} shows")


if __name__ == "__main__":
    main()
