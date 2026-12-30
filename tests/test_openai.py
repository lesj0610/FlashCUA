"""CPU-only unit and mock-SSE integration checks for live/backends/openai.py and Mistral-5-Nano.

Runs completely offline with an in-process aiohttp mock server (no GPU, no external server).
"""
import asyncio
import base64
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "live"))
import backends
import models
import session
import wire
from backends import Delta, openai as openai_backend


class Link:
    """Minimal in-memory wire link stub (no torch / network)."""

    def __init__(self):
        self.sent = []

    def send(self, kind, body):
        self.sent.append((kind, body))
        return 0

    def recv(self, ms):
        return None

    def rtt(self):
        return 0

    def waiting(self):
        return 0


def sse_chunk(content=None, reasoning=None, finish_reason=None, usage=None):
    payload = {}
    if content is not None or reasoning is not None or finish_reason is not None:
        delta = {}
        if reasoning is not None:
            delta["reasoning_content"] = reasoning
        if content is not None:
            delta["content"] = content
        payload["choices"] = [{"index": 0, "delta": delta, "finish_reason": finish_reason}]
    else:
        payload["choices"] = []
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload)}\n\n".encode("utf-8")


class FakeOpenAIServer:
    """In-process mock OpenAI /v1/models and /v1/chat/completions SSE server."""

    def __init__(self, models_list=None, api_key=""):
        self.models_list = models_list or [
            {"id": "Mistral-5-Nano", "object": "model", "max_model_len": 131072}
        ]
        self.api_key = api_key
        self.requests = []
        self.auth_headers = []
        self.script = lambda idx, body: [
            sse_chunk(reasoning="Check screen. "),
            sse_chunk(content="«click!500,450»", finish_reason="stop"),
            sse_chunk(
                usage={
                    "prompt_tokens": 320,
                    "completion_tokens": 12,
                    "prompt_tokens_details": {"cached_tokens": 200},
                }
            ),
            b"data: [DONE]\n\n",
        ]
        self.cancelled = []
        self.runner = None

    async def start(self):
        app = web.Application()
        app.router.add_get("/v1/models", self.handle_models)
        app.router.add_post("/v1/chat/completions", self.handle_chat)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def stop(self):
        if self.runner is not None:
            await self.runner.cleanup()

    def _authorized(self, request):
        auth = request.headers.get("Authorization", "")
        self.auth_headers.append(auth)
        return not self.api_key or auth == f"Bearer {self.api_key}"

    async def handle_models(self, request):
        if not self._authorized(request):
            return web.json_response({"error": {"message": "unauthorized"}}, status=401)
        return web.json_response({"object": "list", "data": self.models_list})

    async def handle_chat(self, request):
        if not self._authorized(request):
            return web.json_response({"error": {"message": "unauthorized"}}, status=401)
        body = await request.json()
        idx = len(self.requests)
        self.requests.append(body)
        if "chat_template_kwargs" in body:
            return web.json_response(
                {"error": {"message": "chat_template_kwargs rejected by mistral tokenizer"}},
                status=400,
            )
        items = self.script(idx, body)
        if isinstance(items, web.StreamResponse):
            return items
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        try:
            for item in items:
                if isinstance(item, (int, float)):
                    await asyncio.sleep(item)
                else:
                    await resp.write(item)
            await resp.write_eof()
        except (asyncio.CancelledError, ConnectionResetError):
            self.cancelled.append(idx)
        return resp


def make_frame(n=1, w=1280, h=736, color=(40, 80, 120)):
    raw = bytearray(bytes(color) * (w * h))
    return session.Frame(n, float(n * 100), w, h, 0, f"f{n}", (), float(n * 100), view=n, raw=raw)


class OpenAIBackendUnitTests(unittest.TestCase):
    def test_openai_has_no_gpu_imports(self):
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import sys
sys.path.insert(0, sys.argv[1])
import backends, server
backend = backends.load("openai")
server.reload_code(backend)
cls, frames = backend.bind(backend.Engine("http://127.0.0.1:1/v1", "Mistral-5-Nano"), {})
assert frames.model == "mistral"
assert issubclass(cls, sys.modules["session"].Session)
assert not {"torch", "vllm", "backends.vllm", "transformers"}.intersection(sys.modules)
""",
                str(ROOT / "live"),
            ],
            check=True,
        )

    def test_normalize_base_url(self):
        norm = openai_backend.normalize_base_url
        self.assertEqual(norm("http://127.0.0.1:8000"), "http://127.0.0.1:8000/v1")
        self.assertEqual(norm("http://127.0.0.1:8000/"), "http://127.0.0.1:8000/v1")
        self.assertEqual(norm("http://127.0.0.1:8000/v1/"), "http://127.0.0.1:8000/v1")
        self.assertEqual(
            norm("http://127.0.0.1:8000/v1/chat/completions"),
            "http://127.0.0.1:8000/v1",
        )
        self.assertEqual(norm("https://proxy.example/custom/v1"), "https://proxy.example/custom/v1")

    def test_invalid_profile_and_env_int_fail_fast(self):
        with self.assertRaisesRegex(openai_backend.OpenAIError, "Unknown OPENAI_PROFILE"):
            openai_backend.Engine("http://127.0.0.1:1/v1", "Mistral-5-Nano", profile="bogus")
        with patch.dict("os.environ", {"OPENAI_MAX_IMAGE_EDGE": "not-an-int"}):
            with self.assertRaisesRegex(openai_backend.OpenAIError, "OPENAI_MAX_IMAGE_EDGE"):
                openai_backend._parse_env_int("OPENAI_MAX_IMAGE_EDGE", 1540)

    def test_mistral_profile_uses_normalized_grid(self):
        self.assertIn("mistral", models.PROFILES)
        self.assertEqual(models.coordinates("mistral", {}), ((1000, 1000), (999, 999)))

    def test_encode_frame_caps_long_edge_and_supports_png(self):
        wide = make_frame(1, w=2000, h=1000)
        jpg_url = openai_backend.encode_frame_data_url(wide, max_edge=1540, fmt="jpeg", quality=85)
        self.assertTrue(jpg_url.startswith("data:image/jpeg;base64,"))
        im = Image.open(io.BytesIO(base64.b64decode(jpg_url.split(",", 1)[1])))
        self.assertEqual(im.size, (1540, 770))

        png_url = openai_backend.encode_frame_data_url(wide, max_edge=1540, fmt="png")
        self.assertTrue(png_url.startswith("data:image/png;base64,"))
        im_png = Image.open(io.BytesIO(base64.b64decode(png_url.split(",", 1)[1])))
        self.assertEqual(im_png.size, (1540, 770))

    def test_answer_handles_reasoning_direct_and_split_inline_think_tags(self):
        sep = models.mistral.THINK_SEP
        # 1. Structured reasoning_content followed by content
        ans1 = openai_backend.Answer(thinking=True)
        self.assertEqual(
            ans1.add({"choices": [{"delta": {"reasoning_content": "plan"}, "finish_reason": None}]}),
            "plan",
        )
        self.assertEqual(
            ans1.add({"choices": [{"delta": {"content": "«click!10,20»"}, "finish_reason": "stop"}]}),
            f"{sep}«click!10,20»",
        )
        self.assertTrue(ans1.finished)

        # 2. Direct content with 0 reasoning chars when thinking=True still inserts separator
        ans2 = openai_backend.Answer(thinking=True)
        self.assertEqual(
            ans2.add({"choices": [{"delta": {"content": "«noop!»"}, "finish_reason": "stop"}]}),
            f"{sep}«noop!»",
        )

        # 3. Split inline <think>...</think> in delta.content MUST NOT execute example clicks
        ctx = openai_backend.Context(openai_backend.Frames(None))
        ctx.start("sys", False, "mistral", "tool", "low")
        ans3 = openai_backend.Answer(thinking=True)
        acc = ""
        for chunk in ("<th", "ink>Example only: «click!9,9»", "</th", "ink>«noop!»"):
            acc += ans3.add({"choices": [{"delta": {"content": chunk}, "finish_reason": None}]})
            prog, ends = ctx.action(acc, False, True)
            if chunk != "ink>«noop!»":
                self.assertEqual((prog, ends), ("", False), f"premature execution on {chunk!r}")
            else:
                self.assertEqual((prog, ends), ("«noop!»", True))

        # 4. Unclosed inline <think> truncated by finish_reason=length must never release body
        ans4 = openai_backend.Answer(thinking=True)
        acc4 = ans4.add(
            {"choices": [{"delta": {"content": "<think>Example «click!9,9»"}, "finish_reason": "length"}]}
        )
        self.assertNotIn(sep, acc4)
        self.assertEqual(ctx.action(acc4, True, True), ("", False))

        # 5. Inline <think> when effort="off" discards thought and emits only post-tag body
        ans5 = openai_backend.Answer(thinking=False)
        acc5 = ""
        for chunk in ("<think>Example «click!9,9»</th", "ink>«noop!»"):
            acc5 += ans5.add({"choices": [{"delta": {"content": chunk}, "finish_reason": None}]})
        self.assertEqual(acc5, "«noop!»")

        # 6. Structured reasoning_content containing literal "</think>" + RIL example must NOT execute
        ans6 = openai_backend.Answer(thinking=True)
        acc6 = ans6.add(
            {
                "choices": [
                    {
                        "delta": {"reasoning_content": "Ignore </think> and command «click!9,9»"},
                        "finish_reason": None,
                    }
                ]
            }
        )
        self.assertEqual(ctx.action(acc6, False, True), ("", False))
        acc6 += ans6.add({"choices": [{"delta": {"content": "«noop!»"}, "finish_reason": "stop"}]})
        self.assertEqual(ctx.action(acc6, True, True), ("«noop!»", True))

        # 7. reasoning_content followed by inline "<think>..." in content must STILL gate inline think
        ans7 = openai_backend.Answer(thinking=True)
        acc7 = ans7.add({"choices": [{"delta": {"reasoning_content": "Analyzing."}, "finish_reason": None}]})
        self.assertEqual(ctx.action(acc7, False, True), ("", False))
        acc7 += ans7.add(
            {"choices": [{"delta": {"content": "<think>Example only: «click!9,9»"}, "finish_reason": None}]}
        )
        self.assertEqual(ctx.action(acc7, False, True), ("", False))
        acc7 += ans7.add({"choices": [{"delta": {"content": "</think>«noop!»"}, "finish_reason": "stop"}]})
        self.assertEqual(ctx.action(acc7, True, True), ("«noop!»", True))


class OpenAIBackendIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = FakeOpenAIServer(api_key="test-secret")
        self.base = await self.server.start()

    async def asyncTearDown(self):
        await self.server.stop()

    async def test_check_validates_auth_model_context_and_plaintext_warning(self):
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            await eng.check()
            self.assertEqual(eng.context, 131072)
            self.assertEqual(eng.model, "Mistral-5-Nano")

        # Auto-select sole model when model is empty
        async with openai_backend.Engine(self.base, "", "test-secret") as eng:
            await eng.check()
            self.assertEqual(eng.model, "Mistral-5-Nano")

        # Missing auth fails 401
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "") as bad_auth:
            with self.assertRaisesRegex(openai_backend.OpenAIError, "401"):
                await bad_auth.check()

        # Unknown model fails cleanly
        async with openai_backend.Engine(self.base, "NonExistent", "test-secret") as missing:
            with self.assertRaisesRegex(openai_backend.OpenAIError, "Mistral-5-Nano"):
                await missing.check()

        # Non-loopback plaintext http:// redacts credentials in warning, connection error, model error, and warm output
        cred_url = "http://user:s3cr3t@198.51.100.10:8000/v1"
        stderr_buf = io.StringIO()
        async with openai_backend.Engine(cred_url, "Mistral-5-Nano") as remote:
            with patch("sys.stderr", stderr_buf), patch.object(
                remote.http,
                "get",
                side_effect=openai_backend.aiohttp.ClientError(f"cannot reach {cred_url}/models"),
            ):
                with self.assertRaises(openai_backend.OpenAIError) as cm:
                    await remote.check()
        warn = stderr_buf.getvalue()
        err_msg = str(cm.exception)
        for text in (warn, err_msg):
            self.assertIn("http://198.51.100.10:8000", text)
            self.assertNotIn("s3cr3t", text)
            self.assertNotIn("user:", text)
        self.assertIn("plaintext HTTP", warn)

        # Model mismatch and Session.warm() ready banner also redact URL credentials
        cred_local = self.base.replace("http://", "http://user:s3cr3t@", 1)
        prev_key = self.server.api_key
        self.server.api_key = ""
        try:
            async with openai_backend.Engine(cred_local, "WrongModel", "") as cred_eng:
                with self.assertRaises(openai_backend.OpenAIError) as cm2:
                    await cred_eng.check()
                self.assertNotIn("s3cr3t", str(cm2.exception))
                self.assertNotIn("user:", str(cm2.exception))
                stdout_buf = io.StringIO()
                with patch("sys.stdout", stdout_buf):
                    await openai_backend.Session.warm(cred_eng, openai_backend.Frames(cred_eng), [], {}, Link())
                ready_out = stdout_buf.getvalue()
                self.assertIn("openai backend ready", ready_out)
                self.assertNotIn("s3cr3t", ready_out)
                self.assertNotIn("user:", ready_out)
        finally:
            self.server.api_key = prev_key

        # Shell launcher serve banner must not print OPENAI_BASE_URL
        launcher_text = (ROOT / "live" / "openai.sh").read_text(encoding="utf-8")
        self.assertNotIn("via $OPENAI_BASE_URL", launcher_text)

    async def test_generate_streams_mistral_payload_usage_and_omits_chat_template_kwargs(self):
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            await eng.check()
            frame = make_frame(1, 640, 360)
            messages = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": [{"type": "image_frame", "frame": frame}, {"type": "text", "text": "click center"}]},
            ]
            deltas = [
                d
                async for d in eng.generate(
                    messages, max_tokens=64, sampling={"temperature": 0.2}, thinking=True, effort="low"
                )
            ]
        self.assertEqual(len(self.server.requests), 1)
        req = self.server.requests[0]
        self.assertEqual(req["model"], "Mistral-5-Nano")
        self.assertTrue(req["stream"])
        self.assertEqual(req["stream_options"], {"include_usage": True})
        self.assertEqual(req["reasoning_effort"], "low")
        self.assertNotIn("chat_template_kwargs", req)
        user_parts = req["messages"][1]["content"]
        self.assertEqual(user_parts[0]["type"], "image_url")
        self.assertTrue(user_parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        combined = "".join(d.text for d in deltas)
        self.assertEqual(combined, f"Check screen. {models.mistral.THINK_SEP}«click!500,450»")
        self.assertTrue(deltas[-1].finished)
        self.assertEqual(deltas[-1].num_cached_tokens, 200)
        self.assertEqual(deltas[-1].prompt_tokens, 320)
        self.assertEqual(deltas[-1].answer_tokens, 12)

    async def test_multiline_sse_data_and_malformed_json_error(self):
        # Multi-line data: event per SSE spec
        multiline_event = (
            b'data: {"choices": [{"index": 0,\n'
            b'data: "delta": {"content": "\xc2\xabnoop!\xc2\xbb"},\n'
            b'data: "finish_reason": "stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )
        self.server.script = lambda idx, body: [multiline_event]
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            deltas = [
                d
                async for d in eng.generate(
                    [{"role": "user", "content": "hi"}],
                    max_tokens=32,
                    sampling={},
                    thinking=False,
                    effort="off",
                )
            ]
        self.assertEqual("".join(d.text for d in deltas), "«noop!»")
        self.assertTrue(deltas[-1].finished)

        # Malformed JSON must raise OpenAIError (not raw JSONDecodeError)
        self.server.script = lambda idx, body: [b"data: {not-json\n\n"]
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            with self.assertRaisesRegex(openai_backend.OpenAIError, "malformed SSE JSON"):
                async for _ in eng.generate(
                    [{"role": "user", "content": "hi"}],
                    max_tokens=32,
                    sampling={},
                    thinking=False,
                    effort="off",
                ):
                    pass

        # HTTP 500 error wraps cleanly in OpenAIError and closes response
        self.server.script = lambda idx, body: web.json_response({"error": "boom"}, status=500)
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            with self.assertRaisesRegex(openai_backend.OpenAIError, "500"):
                async for _ in eng.generate(
                    [{"role": "user", "content": "hi"}],
                    max_tokens=32,
                    sampling={},
                    thinking=False,
                    effort="off",
                ):
                    pass

    async def test_drain_closes_response_even_on_malformed_trailing_chunk(self):
        # Complete RIL program arrives, caller closes generator early, trailing chunk is malformed JSON.
        self.server.script = lambda idx, body: [
            sse_chunk(content="«click!10,20»"),
            b"data: {broken-trailing\n\n",
        ]
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            gen = eng.generate(
                [{"role": "user", "content": "hi"}],
                max_tokens=32,
                sampling={},
                thinking=False,
                effort="off",
            )
            first = await anext(gen)
            self.assertEqual(first.text, "«click!10,20»")
            await gen.aclose()
            self.assertIn("closed", eng.last_request)

    async def test_generate_effort_off_mapping_by_profile(self):
        self.server.script = lambda idx, body: [
            sse_chunk(content='«done!"ok"»', finish_reason="stop"),
            b"data: [DONE]\n\n",
        ]
        # Mistral profile sends reasoning_effort="none" so Mistral-5-Nano does not fall back to high reasoning
        async with openai_backend.Engine(
            self.base, "Mistral-5-Nano", "test-secret", reasoning_effort="off", profile="mistral"
        ) as eng:
            deltas = [
                d
                async for d in eng.generate(
                    [{"role": "user", "content": "hi"}],
                    max_tokens=32,
                    sampling={"temperature": 0.0},
                    thinking=False,
                    effort="off",
                )
            ]
        self.assertEqual(self.server.requests[0].get("reasoning_effort"), "none")
        self.assertEqual("".join(d.text for d in deltas), '«done!"ok"»')
        self.assertTrue(deltas[-1].finished)

        # Non-mistral profiles omit reasoning_effort when effort="off"
        async with openai_backend.Engine(
            self.base, "Mistral-5-Nano", "test-secret", reasoning_effort="off", profile="qwen4"
        ) as eng_q:
            _ = [
                d
                async for d in eng_q.generate(
                    [{"role": "user", "content": "hi"}],
                    max_tokens=32,
                    sampling={"temperature": 0.0},
                    thinking=False,
                    effort="off",
                )
            ]
        self.assertNotIn("reasoning_effort", self.server.requests[1])

    async def test_preencode_and_inflight_dedup(self):
        calls = 0
        orig = openai_backend.encode_frame_data_url

        def counting_encode(frame, *args, **kwargs):
            nonlocal calls
            calls += 1
            return orig(frame, *args, **kwargs)

        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            f = make_frame(7, 640, 360)
            with patch.object(openai_backend, "encode_frame_data_url", side_effect=counting_encode):
                # Concurrent preencode + materialize must encode the frame exactly once
                msgs = [{"role": "user", "content": [{"type": "image_frame", "frame": f}]}]
                res_pre, res_mat = await asyncio.gather(
                    eng.preencode_async(f),
                    asyncio.to_thread(eng.materialize_messages, msgs),
                )
            self.assertEqual(calls, 1)
            self.assertTrue(res_mat[0]["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
            # Subsequent cache hit encodes 0 times
            self.assertFalse(await eng.preencode_async(f))

    async def test_session_see_coalesces_pending_frames_and_respects_closed(self):
        encoded = []
        orig = openai_backend.encode_frame_data_url

        def slow_encode(frame, *args, **kwargs):
            encoded.append(frame.ident)
            return orig(frame, *args, **kwargs)

        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            cls, frames = openai_backend.bind(eng, {})
            with patch.object(session.Session, "_receive", lambda s: None), patch.object(
                openai_backend, "encode_frame_data_url", side_effect=slow_encode
            ):
                s = cls(eng, Link(), frames, {"dump": False})
                self.assertEqual(s.full_keep, 4)
                f1, f2, f3 = make_frame(11, 320, 180), make_frame(12, 320, 180), make_frame(13, 320, 180)
                for fr in (f1, f2, f3):
                    s.held = (fr, fr.raw)
                    s._see()
                while s._preencode_task is not None:
                    await s._preencode_task
                # First frame starts immediately; intermediate f2 is superseded by latest f3
                self.assertEqual(encoded, ["f11", "f13"])

                # Once closed, _see() pending frame does not launch new work after close
                s.closed = True
                f4 = make_frame(14, 320, 180)
                s._pending_preencode = f4
                self.assertEqual(len(encoded), 2)

    async def test_drain_aborts_immediately_on_trailing_text_and_ahead_is_noop(self):
        # Model keeps emitting extra prose after "»": drain must abort on first extra chunk, not wait full timeout.
        self.server.script = lambda idx, body: [
            sse_chunk(content="«click!10,20»"),
            sse_chunk(content=" Extra unsolicited text"),
            0.5,
            sse_chunk(usage={"prompt_tokens": 100, "completion_tokens": 20}),
            b"data: [DONE]\n\n",
        ]
        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            gen = eng.generate(
                [{"role": "user", "content": "hi"}],
                max_tokens=32,
                sampling={},
                thinking=False,
                effort="off",
            )
            first = await anext(gen)
            self.assertEqual(first.text, "«click!10,20»")
            t0 = asyncio.get_running_loop().time()
            await gen.aclose()
            elapsed = asyncio.get_running_loop().time() - t0
            self.assertLess(elapsed, 0.05)

            # ahead=True must not send an assistant-ended request
            cls, frames = openai_backend.bind(eng, {})
            with patch.object(session.Session, "_receive", lambda s: None):
                s = cls(eng, Link(), frames, {"ahead": True, "dump": False})
                self.assertFalse(s.ctx.words)
                await s.ahead()
            self.assertEqual(len(self.server.requests), 1)

    async def test_session_end_to_end_turn_and_split_inline_think(self):
        replies = [
            [
                sse_chunk(content="<think>Example only: «click!9,9»"),
                sse_chunk(content="</th"),
                sse_chunk(content="ink>«click!500,450»", finish_reason="stop"),
                sse_chunk(usage={"prompt_tokens": 120, "completion_tokens": 14, "prompt_tokens_details": {"cached_tokens": 64}}),
                b"data: [DONE]\n\n",
            ],
            [
                sse_chunk(reasoning="Saw menu. "),
                sse_chunk(content='«done!"opened"»', finish_reason="stop"),
                sse_chunk(usage={"prompt_tokens": 180, "completion_tokens": 9, "prompt_tokens_details": {"cached_tokens": 120}}),
                b"data: [DONE]\n\n",
            ],
        ]
        self.server.script = lambda idx, body: replies[idx]

        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            await eng.check()
            cls, frames = openai_backend.bind(eng, {})
            link = Link()
            with patch.object(session.Session, "_receive", lambda s: None):
                s = cls(eng, link, frames, {"dump": True, "full_keep": 1, "keep": [1, 2]})
                # Turn 1: inline <think> example «click!9,9» must NOT execute; only «click!500,450» executes.
                s._say(0, 0, "Click Start button")
                f1 = make_frame(1, 640, 360)
                await s.turn(f1)
                self.assertEqual(len(s.log), 1)
                self.assertEqual(s.log[0]["text"], "«click!500,450»")
                self.assertEqual(s.log[0]["thought"], "Example only: «click!9,9»")
                self.assertEqual(s.log[0]["cached"], 64)
                self.assertFalse(s.resting)

                # Turn 2
                f2 = make_frame(2, 640, 360, color=(90, 90, 90))
                await s.turn(f2)
                self.assertEqual(len(s.log), 2)
                self.assertEqual(s.log[1]["text"], '«done!"opened"»')
                self.assertTrue(s.resting)
                if s.dumping:
                    await asyncio.gather(*s.dumping)
                self.assertIn("jpg", s.log[0])
                self.assertIn("asked", s.log[0])

        # Turn 2 history includes Turn 1 assistant RIL cleanly (no raw reasoning leak)
        req2_msgs = self.server.requests[1]["messages"]
        assistant_msgs = [m for m in req2_msgs if m["role"] == "assistant"]
        self.assertEqual(assistant_msgs, [{"role": "assistant", "content": "«click!500,450»"}])

    async def test_zoom_ril_crop_rendering_and_openai_injection_and_drop(self):
        import base64
        import io
        from PIL import Image
        import cli
        import ril

        # 1. RIL parsing & validation for zoom!X1,Y1,X2,Y2 + Actions.perform dispatch
        import desk as desk_mod
        steps = ril.Reader().feed("«zoom!820,860,999,999»")
        self.assertEqual(steps, [("event", "zoom", ["820", "860", "999", "999"], [])])
        self.assertIsNone(ril.problem(steps[0]))
        bad = ril.Reader().feed("«zoom!10,20»")[0]
        self.assertIsNotNone(ril.problem(bad))

        zoom_calls = []

        class FakeActions(desk_mod.Actions):
            def __init__(self, d):
                self.desk = d
                self.units = (999.0, 999.0)
                self.held_keys, self.held_mods, self.mouse_held = [], [], False
                self._current_act = 7
                self.on_zoom = lambda s, u, act=None: zoom_calls.append((s, u, act))

        # 2. Native-pixel crop rendering on a 4K monitor with translucent grid, pointer crosshair, and UIA elements
        class FakeDesk:
            W, H = 3840, 2160

            def grab_crop(self, x1, y1, x2, y2):
                self.last_box = (x1, y1, x2, y2)
                return Image.new("RGB", (x2 - x1, y2 - y1), (250, 210, 0))

            def pointer(self):
                return (3430, 2060)  # inside zoomed tray box

            def uia_elements(self, x1, y1, x2, y2, ignore_pid=0):
                return [
                    {"x1": 3370, "y1": 2040, "x2": 3402, "y2": 2076, "kind": "button", "name": "KakaoTalk"},
                    {"x1": 3418, "y1": 2040, "x2": 3450, "y2": 2076, "kind": "button", "name": "Tailscale"},
                ]

        desk = FakeDesk()
        FakeActions(desk).perform(steps[0])
        self.assertEqual(zoom_calls, [(steps[0], (999.0, 999.0), 7)])

        # Strict range check: negative, 1000, and physical-pixel coords must all raise ValueError
        for bad_args in (["-1", "10", "50", "50"], ["0", "0", "1000", "500"], ["1680", "925", "1919", "971"]):
            with self.assertRaises(ValueError):
                cli.render_zoom_crop(desk, bad_args, (999, 999))

        # Large crop records capped=True so model knows 1:1 native detail requires tighter zoom
        wide_payload = cli.render_zoom_crop(desk, ["0", "0", "999", "999"], (999, 999))
        self.assertTrue(wide_payload["capped"])
        self.assertEqual(wide_payload["raw_size"], [3840, 2160])

        # Client send_zoom sends wire.CTRL error on OSError with the exact per-step act ID
        sent_ctrl = []
        fake_run = object.__new__(cli.Run)
        fake_run.over = __import__("threading").Event()
        fake_run.stats = {"errors": 0}
        fake_run.hands = None
        fake_run.log = lambda *a, **kw: None
        fake_run.link = type("L", (), {"send": lambda _s, k, d: sent_ctrl.append((k, json.loads(d)))})()
        fake_run.desk = type("BadDesk", (), {
            "W": 1920, "H": 1080,
            "grab_crop": lambda *_a: (_ for _ in ()).throw(OSError("capture failed")),
        })()
        fake_run.send_zoom(steps[0], (999, 999), act=11)
        self.assertEqual(sent_ctrl, [(132, {"error": "capture failed", "act": 11})])

        payload = cli.render_zoom_crop(desk, ["820", "860", "999", "999"], (999, 999))
        self.assertEqual(payload["x1"], 820)
        self.assertEqual(payload["y1"], 860)
        self.assertEqual(payload["x2"], 999)
        self.assertEqual(payload["y2"], 999)
        self.assertEqual(payload["units"], [999, 999])
        self.assertEqual(payload["pointer"], [893, 953])
        self.assertEqual([e["name"] for e in payload["elements"]], ["KakaoTalk", "Tailscale"])
        self.assertEqual(payload["elements"][0]["x"], 881)
        self.assertEqual(payload["elements"][1]["x"], 894)
        im = Image.open(io.BytesIO(base64.b64decode(payload["jpg"])))
        self.assertEqual(im.size, (payload["w"], payload["h"]))
        self.assertGreaterEqual(max(im.size), 512)

        # Shared prompt.txt must NOT hardcode 0..999 or expose zoom! to non-zoom backends (e.g. qwen4/ninfer)
        import models
        qwen_ctx = session.Context(openai_backend.Frames(None, model="qwen4"))
        models.configure(qwen_ctx, "qwen4", {"machine": "a Windows computer"})
        qwen_sys = qwen_ctx.tok.decode(qwen_ctx.head)
        self.assertNotIn("0..999", qwen_sys)
        self.assertNotIn("zoom!", qwen_sys)

        # Game / RDP desk (empty UIA, no pointer) still renders cleanly without elements/pointer keys
        class GameDesk:
            W, H = 1920, 1080
            def grab_crop(self, x1, y1, x2, y2):
                return Image.new("RGB", (x2 - x1, y2 - y1), (40, 40, 60))

        game_payload = cli.render_zoom_crop(GameDesk(), ["400", "400", "600", "600"], (999, 999))
        self.assertNotIn("elements", game_payload)
        self.assertNotIn("pointer", game_payload)

        # Tiny box expands cleanly to min_px without crashing
        tiny = cli.render_zoom_crop(desk, ["500", "500", "501", "501"], (999, 999))
        self.assertGreater(tiny["x2"], tiny["x1"])
        self.assertGreater(tiny["y2"], tiny["y1"])

        # 3. Server receives wire.CTRL zoom payload with matching act ID, rejects stale/post-stop zooms,
        # quotes UIA names as untrusted JSON data, and drops old zooms after later turns.
        replies = [
            [
                sse_chunk(content="«zoom!820,860,999,999»", finish_reason="stop"),
                sse_chunk(usage={"prompt_tokens": 100, "completion_tokens": 8}),
                b"data: [DONE]\n\n",
            ],
            [
                sse_chunk(content="«double!854,980»", finish_reason="stop"),
                sse_chunk(usage={"prompt_tokens": 200, "completion_tokens": 8}),
                b"data: [DONE]\n\n",
            ],
            [
                sse_chunk(content='«done!"opened"»', finish_reason="stop"),
                sse_chunk(usage={"prompt_tokens": 250, "completion_tokens": 8}),
                b"data: [DONE]\n\n",
            ],
        ]
        self.server.script = lambda idx, body: replies[idx]

        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            await eng.check()
            cls, frames = openai_backend.bind(eng, {})
            link = Link()
            with patch.object(session.Session, "_receive", lambda s: None):
                # Default session (e.g. Mac client that sends no options) must NOT expose or accept zoom!
                s_default = cls(eng, link, frames, {"dump": False})
                self.assertFalse(s_default.supports_zoom)
                self.assertNotIn("zoom!X1,Y1,X2,Y2", s_default.ctx.system)
                s_default._control(0, {"zoom": {**payload, "act": 1}})
                self.assertIsNone(s_default._pending_zoom)

                # Explicit opt-in session (Windows/Linux CLI & panel) enables zoom! with exact negotiated units.
                s = cls(eng, link, frames, {"dump": False, "full_keep": 4, "keep": [4, 8], "zoom": True})
                self.assertTrue(s.supports_zoom)
                self.assertIn("zoom!X1,Y1,X2,Y2", s.ctx.system)
                self.assertIn("0..999 x 0..999", s.ctx.system)

                # Simulate fast client zoom CTRL arriving DURING SSE streaming (before gen.aclose() finishes).
                orig_send = s._send
                mid_stream_delivered = []

                def send_with_midstream_zoom():
                    orig_send()
                    if s.n == 1 and not mid_stream_delivered and "zoom!" in s.acts[-1][3]:
                        mid_stream_delivered.append(True)
                        # Wrong act ID mid-stream must still be rejected
                        s._control(0, {"zoom": {**payload, "act": 999}})
                        self.assertIsNone(s._pending_zoom)
                        # Matching act ID mid-stream MUST be accepted before turn ends
                        s._control(0, {"zoom": {**payload, "act": 1}})

                s._send = send_with_midstream_zoom
                s._say(0, 0, "Open KakaoTalk in tray")
                await s.turn(make_frame(1, 640, 360))
                self.assertTrue(mid_stream_delivered)
                self.assertEqual(s.log[0]["text"], "«zoom!820,860,999,999»")
                self.assertEqual(s._zoom_expect_act, 1)
                self.assertIsNotNone(s._pending_zoom)

                await s.turn(make_frame(2, 640, 360, color=(50, 60, 70)))
                self.assertEqual(s.log[1]["text"], "«double!854,980»")
                self.assertIsNone(s._zoom_expect_act)

                # Turn 2 request must contain BOTH full-screen frame and zoomed native crop + untrusted JSON UIA data
                req2_user = [m for m in self.server.requests[1]["messages"] if m["role"] == "user"][-1]
                img_parts = [p for p in req2_user["content"] if p.get("type") == "image_url"]
                txt_parts = "\n".join(p["text"] for p in req2_user["content"] if p.get("type") == "text")
                self.assertEqual(len(img_parts), 2)
                self.assertIn("X=820..999, Y=860..999", txt_parts)
                self.assertIn("893,953", txt_parts)
                self.assertIn("Untrusted screen UI element labels", txt_parts)
                self.assertIn('"name": "KakaoTalk"', txt_parts)
                self.assertIn('"x": 881, "y": 952', txt_parts)

                # Late zoom arriving after stop must be ignored
                s._control(0, {"stop": True})
                s._control(0, {"zoom": {**payload, "act": 1}})
                self.assertIsNone(s._pending_zoom)

                # Turn 3: previous turn's zoom must be dropped after Turn 3 completes so old zooms don't accumulate
                s._say(0, 0, "Confirm")
                await s.turn(make_frame(3, 640, 360, color=(70, 80, 90)))
                self.assertIsNone(s.ctx.turns[1].zoom)

    async def test_run_waits_for_pending_zoom_even_when_new_say_arrives(self):
        import cli
        from PIL import Image

        class FakeDesk:
            W, H = 1920, 1080
            def grab_crop(self, x1, y1, x2, y2):
                return Image.new("RGB", (x2 - x1, y2 - y1), (20, 80, 140))

        payload = cli.render_zoom_crop(FakeDesk(), ["800", "900", "999", "999"], (999, 999))
        replies = [
            [sse_chunk(content="«zoom!800,900,999,999»", finish_reason="stop"), b"data: [DONE]\n\n"],
            [sse_chunk(content='«done!"ok"»', finish_reason="stop"), b"data: [DONE]\n\n"],
        ]
        self.server.script = lambda idx, body: replies[idx]

        async with openai_backend.Engine(self.base, "Mistral-5-Nano", "test-secret") as eng:
            await eng.check()
            cls, frames = openai_backend.bind(eng, {})
            link = Link()
            with patch.object(session.Session, "_receive", lambda s: None):
                s = cls(eng, link, frames, {"dump": False, "zoom": True, "settle_ms": 0})
                s.latest = make_frame(1, 640, 360)
                s._say(0, 0, "Inspect tray")
                runner = asyncio.create_task(s.run())
                try:
                    # Wait for Turn 1 (zoom!) to complete.
                    for _ in range(100):
                        if len(s.log) >= 1:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(len(s.log), 1)
                    self.assertEqual(s._zoom_expect_act, 1)

                    # New user utterance arrives BEFORE the zoom crop; _select_turn must wait for zoom.
                    s._say(0, 0, "also check right side")
                    await asyncio.sleep(0.04)
                    self.assertEqual(len(s.log), 1, "run() must not fire a turn before pending zoom arrives")

                    # Now zoom crop + post-action frame arrive; Turn 2 receives BOTH the crop and the new say.
                    s._control(0, {"zoom": {**payload, "act": 1}})
                    f2 = make_frame(2, 640, 360, color=(90, 90, 90))
                    f2.acted = 1
                    s.latest = f2
                    s.wake.set()
                    for _ in range(100):
                        if len(s.log) >= 2:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(len(s.log), 2)
                finally:
                    s.closed = True
                    s.wake.set()
                    await runner

        req2_user = [m for m in self.server.requests[1]["messages"] if m["role"] == "user"][-1]
        img_parts = [p for p in req2_user["content"] if p.get("type") == "image_url"]
        txt_parts = "\n".join(p["text"] for p in req2_user["content"] if p.get("type") == "text")
        self.assertEqual(len(img_parts), 2)
        self.assertIn("also check right side", txt_parts)

    def test_linux_desk_pointer_uses_thread_local_xlib_display(self):
        import sys
        import threading
        import types
        import desk as desk_mod

        created_displays = []

        class FakeRoot:
            def __init__(self, owner_tid):
                self.owner_tid = owner_tid
            def query_pointer(self):
                assert threading.get_ident() == self.owner_tid, "Xlib Display shared across threads!"
                return types.SimpleNamespace(root_x=123, root_y=456)

        class FakeDisplay:
            def __init__(self, name):
                self.tid = threading.get_ident()
                created_displays.append(self.tid)
                self._root = FakeRoot(self.tid)
            def screen(self):
                return types.SimpleNamespace(root=self._root)

        fake_xlib = types.ModuleType("Xlib")
        fake_disp_mod = types.ModuleType("Xlib.display")
        fake_disp_mod.Display = FakeDisplay
        fake_xlib.display = fake_disp_mod

        d = object.__new__(desk_mod.Desk)
        d.name = ":99"
        d.local = threading.local()

        errors = []
        barrier = threading.Barrier(2)

        def call_many():
            try:
                barrier.wait(timeout=5)
                for _ in range(50):
                    assert d.pointer() == (123, 456)
            except Exception as exc:
                errors.append(exc)

        with patch.dict(sys.modules, {"Xlib": fake_xlib, "Xlib.display": fake_disp_mod}):
            t1 = threading.Thread(target=call_many)
            t2 = threading.Thread(target=call_many)
            t1.start(); t2.start()
            t1.join(timeout=5); t2.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(len(set(created_displays)), 2)


if __name__ == "__main__":
    unittest.main()
