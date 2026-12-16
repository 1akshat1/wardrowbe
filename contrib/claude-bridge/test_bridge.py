import base64
import json
import subprocess
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import bridge

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_1PX).decode()


class FakeRunner:
    """Stands in for `claude -p`: records the call, checks files, returns canned JSON."""

    def __init__(self, result="ok", is_error=False, returncode=0, raise_exc=None):
        self.result = result
        self.is_error = is_error
        self.returncode = returncode
        self.raise_exc = raise_exc
        self.calls = []

    def __call__(self, cmd, prompt, cwd, timeout):
        self.calls.append({
            "cmd": cmd,
            "prompt": prompt,
            "cwd": Path(cwd),
            "files": sorted(p.name for p in Path(cwd).iterdir()),
        })
        if self.raise_exc:
            raise self.raise_exc
        out = json.dumps({
            "type": "result",
            "is_error": self.is_error,
            "result": self.result,
            "num_turns": 2,
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 7},
        })
        return subprocess.CompletedProcess(cmd, self.returncode, stdout=out, stderr="")


def user(content):
    return {"role": "user", "content": content}


class PrepareTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())

    def test_single_text_message_is_prompt(self):
        req = bridge.prepare({"model": "haiku", "messages": [user("hi")]}, self.dir, "haiku")
        self.assertEqual(req.prompt, "hi")
        self.assertEqual(req.image_files, [])

    def test_system_messages_join_system_prompt(self):
        body = {"messages": [{"role": "system", "content": "Be JSON."}, user("tag it")]}
        req = bridge.prepare(body, self.dir, "haiku")
        self.assertIn("Be JSON.", req.system)
        self.assertTrue(req.system.startswith(bridge.BASE_SYSTEM_PROMPT))
        self.assertEqual(req.model, "haiku")

    def test_images_written_and_named_in_prompt(self):
        content = [{"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": {"url": DATA_URL}}]
        req = bridge.prepare({"messages": [user(content)]}, self.dir, "haiku")
        self.assertEqual(req.image_files, ["image1.png"])
        self.assertEqual((self.dir / "image1.png").read_bytes(), PNG_1PX)
        self.assertIn("image1.png", req.prompt)

    def test_multi_turn_becomes_transcript(self):
        body = {"messages": [user("a"), {"role": "assistant", "content": "b"}, user("c")]}
        req = bridge.prepare(body, self.dir, "haiku")
        self.assertIn("<assistant>\nb\n</assistant>", req.prompt)
        self.assertTrue(req.prompt.rstrip().endswith("</user>"))

    def test_rejects_remote_image_urls(self):
        content = [{"type": "image_url", "image_url": {"url": "https://example.com/x.png"}}]
        with self.assertRaises(bridge.BridgeError) as ctx:
            bridge.prepare({"messages": [user(content)]}, self.dir, "haiku")
        self.assertEqual(ctx.exception.status, 400)

    def test_rejects_last_message_not_user(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.prepare({"messages": [user("a"), {"role": "assistant", "content": "b"}]}, self.dir, "haiku")

    def test_rejects_unknown_part(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.prepare({"messages": [user([{"type": "input_audio"}])]}, self.dir, "haiku")


class CommandTests(unittest.TestCase):
    def test_only_read_tool_and_isolation_flags(self):
        req = bridge.PreparedRequest("haiku", "sys", "p", ["image1.png"])
        cmd = bridge.build_command(bridge.Config(), req)
        self.assertEqual(cmd[:2], ["claude", "-p"])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")
        for flag in ("--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"):
            self.assertIn(flag, cmd)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")


class LookupTests(unittest.TestCase):
    def test_lookup_command_has_web_tools_and_never_read(self):
        cmd = bridge.build_lookup_command(bridge.Config())
        tools = cmd[cmd.index("--tools") + 1].split(",")
        self.assertEqual(sorted(tools), ["WebFetch", "WebSearch"])
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], cmd[cmd.index("--tools") + 1])
        self.assertNotIn("Read", " ".join(cmd))
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertNotIn("--dangerously-skip-permissions", cmd)

    def test_chat_command_never_gets_web_tools(self):
        cmd = bridge.build_command(bridge.Config(), bridge.PreparedRequest("haiku", "s", "p", []))
        self.assertNotIn("Web", " ".join(cmd))

    def test_lookup_runs_prompt_in_empty_dir_and_returns_result(self):
        runner = FakeRunner(result='{"candidates":[]}')
        b = bridge.Bridge(bridge.Config(), runner)
        self.assertEqual(b.lookup({"prompt": "find it"}), {"result": '{"candidates":[]}'})
        call = runner.calls[0]
        self.assertEqual(call["prompt"], "find it")
        self.assertEqual(call["files"], [])
        self.assertFalse(call["cwd"].exists())

    def test_lookup_rejects_images_and_other_fields(self):
        b = bridge.Bridge(bridge.Config(), FakeRunner())
        for body in ({"prompt": "x", "messages": []}, {"prompt": "x", "image": DATA_URL}, {"prompt": ""}, {}):
            with self.assertRaises(bridge.BridgeError) as ctx:
                b.lookup(body)
            self.assertEqual(ctx.exception.status, 400)


class BridgeTests(unittest.TestCase):
    def test_complete_returns_openai_shape_and_cleans_up(self):
        runner = FakeRunner(result='{"type":"shirt"}')
        b = bridge.Bridge(bridge.Config(), runner)
        content = [{"type": "text", "text": "tag"}, {"type": "image_url", "image_url": {"url": DATA_URL}}]
        resp = b.complete({"model": "haiku", "messages": [user(content)], "temperature": 0.4})
        self.assertEqual(resp["object"], "chat.completion")
        self.assertEqual(resp["choices"][0]["message"]["content"], '{"type":"shirt"}')
        self.assertEqual(resp["usage"], {"prompt_tokens": 15, "completion_tokens": 7, "total_tokens": 22})
        call = runner.calls[0]
        self.assertEqual(call["files"], ["image1.png"])
        self.assertFalse(call["cwd"].exists(), "temp dir should be removed")

    def test_cli_error_maps_to_error(self):
        b = bridge.Bridge(bridge.Config(), FakeRunner(result="Failed to authenticate: OAuth expired", is_error=True))
        with self.assertRaises(bridge.BridgeError) as ctx:
            b.complete({"messages": [user("x")]})
        self.assertEqual(ctx.exception.status, 401)

    def test_timeout_maps_to_504(self):
        b = bridge.Bridge(bridge.Config(), FakeRunner(raise_exc=subprocess.TimeoutExpired("claude", 1)))
        with self.assertRaises(bridge.BridgeError) as ctx:
            b.complete({"messages": [user("x")]})
        self.assertEqual(ctx.exception.status, 504)

    def test_stream_rejected(self):
        b = bridge.Bridge(bridge.Config(), FakeRunner())
        with self.assertRaises(bridge.BridgeError):
            b.complete({"stream": True, "messages": [user("x")]})


class HttpTests(unittest.TestCase):
    def start(self, cfg, runner):
        server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.make_handler(bridge.Bridge(cfg, runner)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def request(self, url, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_models_and_completion_roundtrip(self):
        base = self.start(bridge.Config(models=["haiku", "sonnet"]), FakeRunner(result="hello"))
        status, models = self.request(base + "/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in models["data"]], ["haiku", "sonnet"])
        status, resp = self.request(base + "/v1/chat/completions", {"model": "haiku", "messages": [user("hi")]})
        self.assertEqual(status, 200)
        self.assertEqual(resp["choices"][0]["message"]["content"], "hello")

    def test_token_required_when_configured(self):
        base = self.start(bridge.Config(token="s3cret"), FakeRunner())
        status, err = self.request(base + "/v1/chat/completions", {"messages": [user("hi")]})
        self.assertEqual(status, 401)
        self.assertEqual(err["error"]["type"], "authentication_error")
        status, _ = self.request(base + "/v1/chat/completions", {"messages": [user("hi")]}, token="s3cret")
        self.assertEqual(status, 200)
        status, _ = self.request(base + "/health")
        self.assertEqual(status, 200)

    def test_lookup_route_requires_token(self):
        base = self.start(bridge.Config(token="s3cret"), FakeRunner(result="{}"))
        status, _ = self.request(base + "/v1/lookup", {"prompt": "find"})
        self.assertEqual(status, 401)
        status, resp = self.request(base + "/v1/lookup", {"prompt": "find"}, token="s3cret")
        self.assertEqual((status, resp), (200, {"result": "{}"}))

    def test_bad_request_returns_openai_error(self):
        base = self.start(bridge.Config(), FakeRunner())
        status, err = self.request(base + "/v1/chat/completions", {"messages": []})
        self.assertEqual(status, 400)
        self.assertIn("message", err["error"])


if __name__ == "__main__":
    unittest.main()
