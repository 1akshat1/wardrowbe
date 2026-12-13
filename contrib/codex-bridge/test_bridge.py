import base64
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from bridge import Bridge, BridgeError, Config, build_command, decode_image

PNG = b"\x89PNG\r\n\x1a\nfake"
JPEG_URL = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8jpeg").decode()


class FakeRunner:
    def __init__(self, home: Path, *, write: bool = True, stdout: str = "", stderr: str = "", rc: int = 0):
        self.home, self.write, self.stdout, self.stderr, self.rc = home, write, stdout, stderr, rc
        self.calls = []

    def __call__(self, cmd, prompt, cwd, timeout):
        self.calls.append((cmd, prompt, cwd))
        if self.write:
            out = self.home / "generated_images" / "sess" / "exec-1.png"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(PNG)
        return subprocess.CompletedProcess(cmd, self.rc, self.stdout, self.stderr)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = Config(codex_home=self.home, codex_bin="codex")

    def tearDown(self):
        self.tmp.cleanup()

    def test_returns_the_generated_png_and_sends_prompt_on_stdin(self):
        runner = FakeRunner(self.home)
        png = Bridge(self.cfg, runner).render({"image": JPEG_URL, "prompt": "flat lay"})
        self.assertEqual(png, PNG)
        cmd, prompt, cwd = runner.calls[0]
        self.assertIn("--image", cmd)
        self.assertTrue(cmd[cmd.index("--image") + 1].endswith("input.jpg"))
        self.assertTrue(prompt.endswith("flat lay"))
        self.assertNotIn("flat lay", cmd)

    def test_ignores_images_older_than_the_request(self):
        old = self.home / "generated_images" / "old" / "exec-0.png"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old")
        past = time.time() - 3600
        import os

        os.utime(old, (past, past))
        with self.assertRaises(BridgeError) as err:
            Bridge(self.cfg, FakeRunner(self.home, write=False, rc=1)).render(
                {"image": JPEG_URL, "prompt": "x"}
            )
        self.assertEqual(err.exception.status, 502)

    def test_usage_limit_becomes_429_with_reset_time(self):
        runner = FakeRunner(
            self.home,
            write=False,
            rc=1,
            stderr="ERROR: You've hit your usage limit. Upgrade to Pro or try again at 7:55 PM.",
        )
        with self.assertRaises(BridgeError) as err:
            Bridge(self.cfg, runner).render({"image": JPEG_URL, "prompt": "x"})
        self.assertEqual(err.exception.status, 429)
        self.assertEqual(err.exception.kind, "usage_limit")
        self.assertIn("7:55 PM", err.exception.message)

    def test_rejects_missing_prompt_and_bad_image(self):
        bridge = Bridge(self.cfg, FakeRunner(self.home))
        with self.assertRaises(BridgeError):
            bridge.render({"image": JPEG_URL})
        with self.assertRaises(BridgeError):
            bridge.render({"image": "data:image/tiff;base64,AAAA", "prompt": "x"})

    def test_decode_accepts_bare_base64(self):
        raw, ext = decode_image(base64.b64encode(b"abc").decode())
        self.assertEqual((raw, ext), (b"abc", ".jpg"))

    def test_command_is_read_only_and_skips_git_check(self):
        cmd = build_command(self.cfg, Path("/tmp/x.jpg"))
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")


if __name__ == "__main__":
    unittest.main()
