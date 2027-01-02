"""Runs the updater against a pretend archive.org on this machine, with real video files."""
import http.server
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "update_lineup.py"


def make_video(path, audio):
    source = {"tone": ["-f", "lavfi", "-i", "sine=440:duration=40"],
              "silent": ["-f", "lavfi", "-i", "anullsrc=d=40"], "none": []}[audio]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x120:r=10:d=40",
                    *source, "-shortest", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)], check=True)


class FakeArchive(http.server.BaseHTTPRequestHandler):
    media, uploads, down, queries = None, {}, False, []

    def log_message(self, *args):
        pass

    def reply(self, status, body, headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if FakeArchive.down:
            return self.reply(503, b"down")
        if url.path == "/advancedsearch.php":
            query = urllib.parse.parse_qs(url.query)["q"][0]
            FakeArchive.queries.append(query)
            docs = [{"identifier": i, "title": u["title"]} for i, u in self.uploads.items()
                    if f"title:{u['show']}" in query]
            return self.reply(200, json.dumps({"response": {"docs": docs}}).encode())
        parts = urllib.parse.unquote(url.path).split("/", 3)
        upload = self.uploads.get(parts[2])
        if parts[1] == "metadata":
            if upload and upload.get("blips"):
                upload["blips"] -= 1
                return self.reply(200, b"{}")
            if not upload or upload.get("gone"):
                return self.reply(200, b"{}")
            return self.reply(200, json.dumps({
                "metadata": {"collection": upload.get("collection", "tv"), "creator": upload.get("creator", "")},
                "files": [{"name": "ep 1.mp4", "length": "40"},
                          {"name": "ep 1.ia.mp4", "length": upload.get("length", "0:40")},
                          {"name": "bumper.mp4", "length": "5"}, {"name": "cover.jpg"}]}).encode())
        if not upload or upload.get("forbidden"):
            return self.reply(403, b"")
        data = (self.media / f"{upload['video']}.mp4").read_bytes()
        wanted = self.headers.get("Range")
        if not wanted:
            return self.reply(200, data, [("Accept-Ranges", "bytes")])
        first, _, last = wanted.removeprefix("bytes=").partition("-")
        first, last = int(first), min(int(last or len(data)), len(data) - 1)
        self.reply(206, data[first:last + 1], [("Accept-Ranges", "bytes"),
                                               ("Content-Range", f"bytes {first}-{last}/{len(data)}")])


class UpdaterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media_dir = tempfile.TemporaryDirectory()
        FakeArchive.media = Path(cls.media_dir.name)
        for kind in ("tone", "silent", "none"):
            make_video(FakeArchive.media / f"{kind}.mp4", kind)
        (FakeArchive.media / "broken.mp4").write_bytes(b"not a video" * 500)
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeArchive)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.media_dir.cleanup()

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.remote, self.repo, self.state = root / "remote.git", root / "repo", root / "state"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.remote], check=True)
        subprocess.run(["git", "clone", "-q", self.remote, self.repo], check=True, capture_output=True)
        self.git("config", "user.name", "Updater")
        self.git("config", "user.email", "updater@localhost")
        self.save("shows.json", {"skipTitles": "fan ?made", "channels": [
            {"id": "food", "shows": [{"name": "Chef", "query": "title:chef", "minSeconds": 30}]},
            {"id": "kids", "review": True, "shows": [{"name": "Toon", "query": "title:toon"}]},
            {"id": "old", "shows": [{"name": "Mime", "query": "title:mime", "allowSilent": True}]}]})
        FakeArchive.down, FakeArchive.queries = False, []
        FakeArchive.uploads = {
            "chef-good": {"show": "chef", "title": "Good", "video": "tone"},
            "chef-silent": {"show": "chef", "title": "Silent", "video": "silent"},
            "chef-no-audio": {"show": "chef", "title": "No audio track", "video": "none"},
            "chef-broken": {"show": "chef", "title": "Broken", "video": "broken"},
            "chef-forbidden": {"show": "chef", "title": "Locked", "video": "tone", "forbidden": True},
            "chef-stream": {"show": "chef", "title": "Stream", "video": "tone", "collection": ["stream_only"]},
            "chef-fan": {"show": "chef", "title": "FANMADE chef", "video": "tone"},
            "chef-trailer": {"show": "chef", "title": "Trailer", "video": "tone", "length": "25"},
            "toon-new": {"show": "toon", "title": "Toon", "video": "tone"},
            "mime-silent": {"show": "mime", "title": "Mime", "video": "silent"}}

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout

    def save(self, name, value):
        (self.repo / name).write_text(json.dumps(value))
        self.git("add", name)
        self.git("commit", "-qm", name)
        self.git("push", "-q", "-u", "origin", "HEAD")

    def update(self, day, *extra, ok=True):
        result = subprocess.run(
            [sys.executable, SCRIPT, self.repo, "--state", self.state, "--delay", "0", "--today", f"2026-12-{day:02}",
             "--archive", f"http://127.0.0.1:{self.server.server_port}", *extra], capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def listed(self, channel):
        """What the app would see: the version on the remote, not the local files."""
        text = self.git("show", f"origin/main:channels/{channel}.json")
        return [i["i"] for show in json.loads(text)["shows"] for i in show["items"]]

    def manifest(self):
        return json.loads(self.git("show", "origin/main:manifest.json"))

    def test_only_good_uploads_are_published(self):
        self.update(1)
        self.assertEqual(self.listed("food"), ["chef-good"])
        self.assertEqual(self.listed("old"), ["mime-silent"])
        item = json.loads((self.repo / "channels/food.json").read_text())["shows"][0]["items"][0]
        self.assertEqual(item["f"], [["ep 1.ia.mp4", 40.0]])

    def test_new_upload_arrives_without_reshuffling(self):
        self.update(1)
        before = self.manifest()
        self.update(2)
        self.assertEqual(self.manifest(), before)
        FakeArchive.uploads = {"chef-later": {"show": "chef", "title": "Later", "video": "tone"},
                               **FakeArchive.uploads}
        self.update(3)
        self.assertEqual(self.listed("food"), ["chef-good", "chef-later"])
        after = self.manifest()
        self.assertNotEqual(after["version"], before["version"])
        self.assertEqual(after["channels"]["old"], before["channels"]["old"])
        self.assertIn("publicdate:[2026-11-29 TO", " ".join(FakeArchive.queries))

    def test_review_channel_waits_for_approval(self):
        self.update(1)
        self.assertEqual(self.listed("kids"), [])
        self.assertIn("kids/Toon", json.loads((self.repo / "pending.json").read_text()))
        self.save("overrides.json", {"approve": ["toon-new"]})
        self.update(2)
        self.assertEqual(self.listed("kids"), ["toon-new"])
        self.assertEqual(json.loads((self.repo / "pending.json").read_text()), {})

    def test_adult_upload_waits_for_approval_on_any_channel(self):
        FakeArchive.uploads["chef-adult"] = {"show": "chef", "title": "Chef 69", "video": "tone", "creator": "Pink Pineapple"}
        self.update(1)
        self.assertEqual(self.listed("food"), ["chef-good"])
        pending = json.loads((self.repo / "pending.json").read_text())
        self.assertEqual([i["i"] for i in pending["food/Chef"]], ["chef-adult"])

    def test_blocked_upload_disappears(self):
        self.update(1)
        self.save("overrides.json", {"block": ["chef-good"]})
        self.update(2, "--force")
        self.assertEqual(self.listed("food"), [])

    def test_outage_changes_nothing(self):
        self.update(1)
        before = self.manifest()
        FakeArchive.down = True
        for day in range(2, 7):
            self.update(day)
        self.assertEqual(self.manifest(), before)

    def test_dead_upload_needs_three_days_to_drop(self):
        self.update(1)
        FakeArchive.uploads["chef-good"]["gone"] = True
        self.update(2)
        self.update(2)
        self.update(3)
        self.assertEqual(self.listed("food"), ["chef-good"])
        self.assertIn("Refusing to publish", self.update(4, ok=False))
        self.assertEqual(self.listed("food"), ["chef-good"])
        self.update(5, "--force")
        self.assertEqual(self.listed("food"), [])

    def test_upload_still_converting_is_tried_again(self):
        self.update(1)
        FakeArchive.uploads["chef-forbidden"].pop("forbidden")
        self.update(2)
        self.assertEqual(self.listed("food"), ["chef-good", "chef-forbidden"])

    def test_failed_push_is_sent_next_time(self):
        self.update(1)
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        FakeArchive.uploads["chef-later"] = {"show": "chef", "title": "Later", "video": "tone"}
        self.update(2, ok=False)
        self.assertEqual(self.listed("food"), ["chef-good"])
        hook.unlink()
        self.update(3)
        self.assertEqual(self.listed("food"), ["chef-good", "chef-later"])

    def test_one_bad_answer_is_not_a_strike(self):
        self.update(1)
        FakeArchive.uploads["chef-good"]["blips"] = 1
        self.assertNotIn("gone", self.update(2))

    def test_short_parts_add_up_to_a_full_run(self):
        self.update(1, "--max-searches", "2", "--max-checks", "1")
        self.assertEqual(json.loads((self.repo / "status.json").read_text())["searchesLeft"], 1)
        for _ in range(12):
            self.update(1, "--max-searches", "1", "--max-checks", "1")
        status = json.loads((self.repo / "status.json").read_text())
        self.assertEqual((status["searchesLeft"], status["checksLeft"]), (0, 0))
        self.assertEqual(self.listed("food"), ["chef-good"])
        self.assertEqual(self.listed("old"), ["mime-silent"])

    def test_lost_memory_keeps_the_lineup(self):
        self.update(1)
        before = self.manifest()
        (self.state / "state.json").unlink()
        self.update(2)
        self.assertEqual(self.manifest(), before)

    def test_edit_on_github_during_a_run_survives(self):
        self.update(1)
        other = Path(self.dir.name) / "other"
        subprocess.run(["git", "clone", "-q", self.remote, other], check=True)
        config = json.loads((other / "shows.json").read_text())
        config["channels"][0]["name"] = "Renamed"
        (other / "shows.json").write_text(json.dumps(config))
        for args in (["add", "."], ["-c", "user.name=a", "-c", "user.email=a@localhost", "commit", "-qm", "x"], ["push", "-q"]):
            subprocess.run(["git", "-C", other, *args], check=True)
        self.update(2)
        self.assertIn("Renamed", self.git("show", "origin/main:channels/food.json"))


if __name__ == "__main__":
    unittest.main()
