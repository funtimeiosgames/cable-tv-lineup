# 90s Cable TV show list updater

Every night this searches archive.org for new uploads of each show, plays a few
seconds of each to weed out silent or broken ones, and pushes updated lists to
GitHub. The app reads them from there, so new shows don't need a new build.

Status: live. The app reads these lists from build 12 on, so whatever is pushed here
shows up on phones after the next 4 AM reset. Keep the layout of `manifest.json` and
`channels/*.json` as it is, or change the app first. A new channel still needs a build.
The nightly run isn't installed on a server yet, so Claude runs the script weekly with
`run_part.sh`.

## Files in the repo

| File | Who edits it | What it is |
|---|---|---|
| `overrides.json` | you | `{"block": [upload ids], "approve": [upload ids]}` |
| `shows.json` | `export_lineup.py` | channels, shows and searches, made from the app's `Tools/lineup.txt` |
| `manifest.json` | nightly run | version and checksum of each channel list; the app checks this daily |
| `channels/<id>.json` | nightly run | one channel, in the same layout as in the app's `Catalog.json` |
| `pending.json` | nightly run | uploads waiting for your approval: everything new on kids channels, and anything whose page has adult words |
| `status.json` | nightly run | when the last run finished and what changed |

An upload's id is the last part of its archive.org address.

## Changing channels or shows

Edit `Tools/lineup.txt` in the app project as before and rebuild its catalog. Then run

    python3 export_lineup.py "/path/to/90s Cable TV" /path/to/cable-tv-lineup

and commit the result. Uploads found since the last export are kept.

Each show in `shows.json` can have:

- `minSeconds`: shorter videos are ignored. 480 normally, 0 for shows made of clips.
- `allowSilent`: for yule logs and silent films.
- `audio`: old-time radio and audiobooks (MP3).

A channel with `"review": true` waits for your approval. That is every kids channel.

## Set up on the Linux server

Needs Python 3.9 or later, git and ffmpeg (`sudo apt install git ffmpeg` on Debian or Ubuntu).

1. Make a key that can write to this one repo and nothing else:
   `ssh-keygen -t ed25519 -N "" -f ~/.ssh/cable_lineup`
   Add `~/.ssh/cable_lineup.pub` on GitHub under the repo's Settings > Deploy keys,
   with "Allow write access" ticked.
2. Get the repo:
   `git -c core.sshCommand="ssh -i ~/.ssh/cable_lineup" clone git@github.com:funtimeiosgames/cable-tv-lineup.git ~/cable-tv-lineup`
   then, inside it:
   `git config core.sshCommand "ssh -i ~/.ssh/cable_lineup"`,
   `git config user.name "Lineup updater"` and `git config user.email "updater@localhost"`.
3. Try a short run that leaves GitHub alone:
   `python3 update_lineup.py . --state /tmp/lineup-try --no-push --max-searches 40 --max-checks 10 --max-rechecks 10 --max-minutes 8`
   then undo it with `git checkout -- . && git clean -fd`.
4. Turn on the nightly run:
   `mkdir -p ~/.config/systemd/user && cp systemd/* ~/.config/systemd/user/`
   `systemctl --user daemon-reload && systemctl --user enable --now cable-lineup.timer`
   `sudo loginctl enable-linger $USER` (keeps it running when you are logged out)

See the last run with `journalctl --user -u cable-lineup -n 50`.

## Safety rules

- Trouble reaching archive.org never removes anything.
- An upload is dropped only after failing on three different days.
- If more than 10% of the lineup would vanish, nothing is published until you run it with `--force`.
- Adding an upload reshuffles the order that show's uploads air in, so the app should only
  switch lists at 4 AM.

A run searches 500 shows, so each of the 1,275 shows gets its turn about every three days.
Change that with `--max-searches`.

## Tests

`python3 tests/test_update.py` runs it against a pretend archive.org with real video files.
