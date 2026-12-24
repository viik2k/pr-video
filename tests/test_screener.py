"""python -m unittest discover tests    (needs ffmpeg and git; talks to nothing outside this machine)"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/screener/scripts"))
import screener as sc  # noqa: E402

PY = f'"{sys.executable}"'
HEAD = 'title = "Test"\n'


class Temp(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve()
        p = mock.patch.object(sc, "DENY_FILES", [self.dir / "deny", self.dir / "old-deny"])
        p.start()
        self.addCleanup(p.stop)

    def script(self, code):
        (self.dir / "s.py").write_text(code, "utf-8")
        return f"run = '{PY} s.py'\n"

    def render(self, toml):
        (self.dir / "d.toml").write_text(HEAD + toml, "utf-8")
        with mock.patch("builtins.print"):
            sc.render(Namespace(storyboard=str(self.dir / "d.toml"), out=None))
        return self.dir / ".screener"

    def refuses(self, toml, message):
        with self.assertRaises(sc.Fail) as e:
            self.render(toml)
        self.assertIn(message, str(e.exception))
        self.assertFalse((self.dir / ".screener/demo.mp4").exists())
        return str(e.exception)


class Terminal(Temp):
    def plain(self, cells):
        return "".join(c for c, _ in cells)

    def test_colours_and_escapes(self):
        cells, style = sc.parse("\x1b[1;31mred\x1b[0m \x1b[42;30mPASS\x1b[0m\x1b[K \x1b]0;title\x07\x1b[38;5;196mx", sc.PLAIN)
        self.assertEqual(self.plain(cells), "red PASS x")
        self.assertEqual(cells[0][1], (sc.BASE16[1], True))
        self.assertEqual(cells[4][1][0], sc.BASE16[0])
        self.assertEqual(style[0], "ff0000")

    def test_ass_escaping(self):
        self.assertEqual(sc.esc(r"a\N{b}"), "a\\\u2060N\\{b\\}")

    def test_wrap(self):
        self.assertEqual([len(r) for r in sc.wrap([("x", sc.PLAIN)] * (sc.COLS + 5))], [sc.COLS, 5])

    def test_capture_progress_and_crlf(self):
        self.script("import sys;sys.stdout.buffer.write(b'1%\\r2%\\r\\nend\\r\\nlast')")
        lines, code, _ = sc.capture(f"{PY} s.py", self.dir, None, 30)
        self.assertEqual([(t, o) for _, t, o in lines], [("1%", False), ("2%", True), ("end", False), ("last", False)])
        self.assertEqual(code, 0)

    def test_timeout_and_strays_do_not_hang(self):
        nap = "[sys.executable,'-c','import time;time.sleep(15)']"
        start = time.monotonic()
        self.script(f"import subprocess,sys;subprocess.run({nap})")
        with self.assertRaisesRegex(sc.Fail, "timed out"):
            sc.capture(f"{PY} s.py", self.dir, None, 2)
        self.script(f"import subprocess,sys;print('up',flush=True);subprocess.Popen({nap})")
        lines, code, _ = sc.capture(f"{PY} s.py", self.dir, None, 30)
        self.assertEqual(([x[1] for x in lines], code), (["up"], 0))
        self.assertLess(time.monotonic() - start, 12)

    def test_chatty_command_still_times_out(self):
        self.script("import time\nwhile 1: print('y', flush=True); time.sleep(.05)")
        with self.assertRaisesRegex(sc.Fail, "timed out"):
            sc.capture(f"{PY} s.py", self.dir, None, 1)


class Guarding(Temp):
    def test_blocks_private_details(self):
        said = self.refuses("[[scene]]\n" + self.script(
            "print('up at 192.168.1.20'); print('password=hunter2hunter2'); print('nas.local')"), "private IP: 192.168.1.20")
        self.assertIn("internal hostname: nas.local", said)
        self.assertIn("credential", said)
        self.assertNotIn("hunter2", said)

    def test_secret_split_by_colour(self):
        g = sc.Guard({})
        g.clean(sc.parse("ghp_\x1b[31m" + "a1B2" * 9, sc.PLAIN)[0], "x")
        self.assertIn("access token", g.found[0])

    def test_allow_does_not_cover_secrets(self):
        g = sc.Guard({"allow": [".*"]})
        g.text("10.0.0.1", "x")
        self.assertFalse(g.found)
        g.text("token: abcdefgh", "x")
        self.assertTrue(g.found)

    def test_redact_home_and_deny_file(self):
        sc.DENY_FILES[0].write_text("# mine\nbig-secret-box\n")
        sc.DENY_FILES[1].write_text("older-box\n")
        g = sc.Guard({"redact": [r"10\.0\.0\.\d+"]})
        name = Path.home().name
        self.assertEqual(g.text(f"C:\\Users\\{name}\\x /home/{name}/y 10.0.0.7", "x"), "~\\x ~/y ████████")
        self.assertFalse(g.found)
        g.text("ssh big-secret-box", "x")
        self.assertIn("deny entry 2", g.found[0])
        g.text("ssh older-box", "x")
        self.assertIn("old-deny entry 1", g.found[1])

    def test_captions_and_commands_are_checked(self):
        self.refuses('[[scene]]\ncaption = "see 10.1.2.3"\n' + self.script("print(1)"), "scene 1, caption")
        self.refuses("[[scene]]\nrun = 'echo 10.1.2.3'\n", "scene 1, command")

    def test_ordinary_text_passes(self):
        g = sc.Guard({})
        g.text("127.0.0.1:8000 v10.2.3 threading.local() settings.local.json 12 passed tokens: 5", "x")
        self.assertEqual(g.found, [])


class Storyboard(Temp):
    def test_wrong_exit_and_missing_text(self):
        self.refuses("[[scene]]\n" + self.script("print('boom'); raise SystemExit(3)"), "exit 3, expected 0")
        self.refuses("[[scene]]\nexpect='nope'\n" + self.script("print('hi')"), "never matched")

    def test_typo_and_length(self):
        self.refuses("[[scene]]\nexpct='x'\n" + self.script(""), "no key expct")
        self.refuses("max_seconds = 3\n[[scene]]\n" + self.script("print(1)"), "over the 3 s limit")

    def test_every_scene_kind(self):
        for name, src, extra in (("a.png", "color=red:s=300x900", ["-frames:v", "1"]),
                                 ("b.png", "testsrc2=s=901x301", ["-frames:v", "1"]),
                                 ("c.mp4", "testsrc2=s=800x600:d=6", [])):
            sc.ffmpeg("-f", "lavfi", "-i", src, *extra, self.dir / name)
        out = self.render("""[[scene]]
clip = "c.mp4"
start = 1
end = 5
speed = 2
[[scene]]
image = "a.png"
seconds = 1
[[scene]]
before = "a.png"
after = "b.png"
seconds = 1
[[scene]]
exit = 1
expect = "^FAIL"
hold = 1
""" + self.script("print('FAIL'); raise SystemExit(1)"))
        self.assertAlmostEqual(sc.seconds(out / "demo.mp4"), 2.5 + 2 + 1 + 1 + 3.2, delta=1.2)
        self.assertGreater((out / "demo.gif").stat().st_size, 1000)
        self.assertEqual((out / ".gitignore").read_text(), "*\n")


class Posting(Temp):
    def setUp(self):
        super().setUp()
        self.out = self.dir / "out"
        self.out.mkdir()
        (self.out / "demo.gif").write_bytes(b"GIF\r\n\x00")
        (self.out / "demo.mp4").write_bytes(b"MP4\n\xff")
        old = os.getcwd()
        self.addCleanup(os.chdir, old)

    def git(self, *a, cwd=None):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        return subprocess.run(["git", *who, *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def args(self, **kw):
        return Namespace(**{"dir": str(self.out), "pr": 7, "remote": "origin", "branch": "pr-media", "url": None,
                            "dry_run": False} | kw)

    def test_remotes(self):
        for url, want in {"git@github.com:a/b.git": ("https", "github.com", "a", "b"),
                          "https://github.com/a/b": ("https", "github.com", "a", "b"),
                          "https://user@git.example.com/a/b.c.git": ("https", "git.example.com", "a", "b.c"),
                          "ssh://git@git.example.com:2222/a/b.git": ("https", "git.example.com", "a", "b"),
                          "http://localhost:3000/a/b": ("http", "localhost:3000", "a", "b")}.items():
            self.assertEqual(sc.parse_remote(url), want)

    def test_body_is_replaced_not_stacked(self):
        once = sc.with_video("Fixes the thing.", "g1", "m1")
        twice = sc.with_video(once, "g2", "m2")
        self.assertEqual(twice.count(sc.START), 1)
        self.assertTrue("g2" in twice and "g1" not in twice and twice.endswith("Fixes the thing.\n"))

    def test_video_posted_under_the_old_name_is_replaced(self):
        old = "<!-- pr-video:start -->\ng1\n<!-- pr-video:end -->\n\nFixes the thing.\n"
        new = sc.with_video(old, "g2", "m2")
        self.assertEqual(new, sc.with_video("Fixes the thing.", "g2", "m2"))

    def test_github_media_branch(self):
        self.git("init", "-q", "--bare", "hub.git", cwd=self.dir)
        self.git("init", "-q", "-b", "main", "work", cwd=self.dir)
        work = self.dir / "work"
        os.chdir(work)
        for k, v in (("user.name", "t"), ("user.email", "t@example.com"), ("core.autocrlf", "true")):
            self.git("config", k, v)
        (work / "f").write_text("x")
        self.git("add", "f")
        self.git("commit", "-qm", "one")
        self.git("remote", "add", "origin", str(self.dir / "hub.git"))
        (work / "f").write_text("dirty")
        before = self.git("status", "--porcelain"), self.git("rev-parse", "HEAD")
        real, edits = sc.sh, []

        def fake(a, **kw):
            if a[0] == "gh":
                edits.append((a[2], kw.get("input")))
                return Namespace(stdout=json.dumps({"url": "https://github.com/o/r/pull/7", "body": "Hello"}))
            if a[1:3] == ["remote", "get-url"]:
                return Namespace(stdout="git@github.com:o/r.git\n")
            return real(a, **kw)

        with mock.patch.object(sc, "sh", fake), mock.patch("builtins.print"):
            sc.post(self.args(dry_run=True))
            self.assertEqual(self.git("ls-remote", "origin"), "")
            self.assertEqual([e[0] for e in edits], ["view"])
            sc.post(self.args())
            (self.out / "demo.gif").write_bytes(b"GIF2")
            sc.post(self.args())
        self.git("fetch", "-q", "origin", "pr-media")
        names = self.git("ls-tree", "--name-only", "FETCH_HEAD").splitlines()
        self.assertEqual(len(names), 3)                       # two gifs, one unchanged mp4
        self.assertEqual(self.git("rev-list", "--count", "FETCH_HEAD"), "2")
        mp4 = next(n for n in names if n.endswith("mp4"))
        blob = subprocess.run(["git", "show", f"FETCH_HEAD:{mp4}"], capture_output=True).stdout
        self.assertEqual(blob, b"MP4\n\xff")
        self.assertIn(f"https://github.com/o/r/blob/pr-media/{mp4}?raw=true", edits[-1][1])
        self.assertEqual((self.git("status", "--porcelain"), self.git("rev-parse", "HEAD")), before)

    def test_forgejo(self):
        seen = []

        class Fake(BaseHTTPRequestHandler):
            def reply(self):
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path, self.headers["Authorization"], data))
                out = json.dumps({"body": "Hi", "html_url": "http://f/pulls/7",
                                  "browser_download_url": f"http://f/att/{len(seen)}"}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            do_GET = do_POST = do_PATCH = reply

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        os.chdir(self.dir)
        self.git("init", "-q")
        self.git("remote", "add", "origin", f"http://127.0.0.1:{srv.server_port}/o/r.git")
        with mock.patch.dict(os.environ, {"FORGEJO_TOKEN": "t0"}), mock.patch("builtins.print"):
            sc.post(self.args(dry_run=True))
            self.assertEqual([s[0] for s in seen], ["GET"])
            sc.post(self.args())
        self.assertEqual([s[0] for s in seen[1:]], ["GET", "POST", "POST", "PATCH"])
        self.assertEqual(seen[2][1:3], ("/api/v1/repos/o/r/issues/7/assets", "token t0"))
        self.assertIn(b"GIF\r\n\x00", seen[2][3])
        self.assertIn("http://f/att/3", json.loads(seen[-1][3])["body"])


if __name__ == "__main__":
    unittest.main()
