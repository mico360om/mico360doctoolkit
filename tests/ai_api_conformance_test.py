"""The AI client follows the MICO360 AI platform API guide (Connect 2.6.31).

* Requests: https://ai.mico360.com:5310/v1 + /chat/completions and /models,
  ``Authorization: Bearer``, JSON body with ``model``/``messages``/``stream``;
  system messages stay ``role: system``; no ``response_format`` is sent.
* NUL characters (U+0000) are removed from the text sent (relay 2.6.30 refuses
  them with 400), without changing the caller's messages.
* A ``warning`` in the answer (model substitution, §6) is logged.
* Errors (§8): the OpenAI and native envelopes give the server's reason; 403
  mentions models as well as capabilities; 413 names the text limit;
  ``Retry-After`` on 429/503 is honoured (short: retried; long: told to the
  user, not retried); 502/504 are never retried; a 5xx carries the
  ``X-Mico-Correlation-Id`` reference.
* Timeouts (§7): at least 120 s, and 180 s for OCR clean-up batches.
* An empty model list is not blamed on the key.
* Saved keys (``b64:``/``dpapi:``, ``ai_key_origin``) still load.

Offline: urllib's opener is replaced by a scripted fake, so nothing touches
the network. Run:  python tests/ai_api_conformance_test.py
"""
from __future__ import annotations

import http.client
import io
import json
import logging
import os
import sys
import tempfile
import urllib.error
from pathlib import Path

if not os.environ.get("MICO360_SETTINGS_FILE"):
    os.environ["MICO360_SETTINGS_FILE"] = os.path.join(
        tempfile.mkdtemp(prefix="mico360_aiconf_"), "DocToolkit.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
except Exception:
    pass

failures: list[str] = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


KEY = "mico_" + "0123456789abcdef" * 3          # a made-up test key


def _ok_chat(content="Paris.", **extra):
    return {"id": "JOB-1", "object": "chat.completion", "model": "qwen2.5:0.5b",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}],
            **extra}


class _Resp:
    def __init__(self, obj):
        self._b = json.dumps(obj).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(url, code, body=None, headers=None):
    hdrs = http.client.HTTPMessage()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    raw = b"" if body is None else (body if isinstance(body, bytes)
                                    else json.dumps(body).encode("utf-8"))
    return urllib.error.HTTPError(url, code, "err", hdrs, io.BytesIO(raw))


class FakeOpener:
    """Stands in for ai._opener: records each request, then answers from a
    script of (status, body, headers) tuples — the last one repeats."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []          # (method, url, headers, body, timeout)

    def open(self, req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        self.calls.append((req.get_method(), req.full_url,
                           {k.lower(): v for k, v in req.header_items()},
                           body, timeout))
        status, obj, headers = self.script[min(len(self.calls) - 1,
                                               len(self.script) - 1)]
        if status == 200:
            return _Resp(obj)
        raise _http_error(req.full_url, status, obj, headers)


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


def main() -> int:
    from mico360.core import ai, ocr_ai

    orig_opener, orig_sleep = ai._opener, ai.time.sleep
    ai.time.sleep = lambda s: None            # no real backoff waits in tests
    cfg = ai.AiConfig(enabled=True, source=ai.SOURCE_SYSTEM, api_key=KEY,
                      model="qwen2.5:0.5b")

    def run(script, fn):
        fake = FakeOpener(script)
        ai._opener = fake
        try:
            try:
                return fake, fn(), None
            except ai.AiError as exc:
                return fake, None, exc
        finally:
            ai._opener = orig_opener

    try:
        # --- request shape (§4, §5) ---------------------------------------
        msgs = [{"role": "system", "content": "You answer in one sentence."},
                {"role": "user", "content": "What is the capital of France?"}]
        fake, text, err = run([(200, _ok_chat(), {})],
                              lambda: ai.chat(cfg, msgs))
        method, url, hdrs, body, timeout = fake.calls[0]
        check("chat answer is choices[0].message.content", text == "Paris.", repr(text))
        check("POST to https://ai.mico360.com:5310/v1/chat/completions",
              method == "POST" and url == "https://ai.mico360.com:5310/v1/chat/completions",
              f"{method} {url}")
        check("key sent as Authorization: Bearer",
              hdrs.get("authorization") == f"Bearer {KEY}")
        check("JSON content type and Accept",
              hdrs.get("content-type") == "application/json"
              and hdrs.get("accept") == "application/json")
        check("body has model, messages and stream=false",
              body.get("model") == "qwen2.5:0.5b" and body.get("stream") is False
              and isinstance(body.get("messages"), list), body)
        check("the system message is sent as role 'system', unchanged",
              body["messages"][0] == msgs[0] and len(body["messages"]) == 2)
        check("no response_format is sent (JSON mode deliberately unused)",
              "response_format" not in body)
        check("chat waits at least 120 s (guide §7)", timeout >= 120, timeout)

        fake, models, err = run([(200, {"object": "list", "data": [
            {"id": "qwen2.5:0.5b", "object": "model"},
            {"id": "llama3.1:latest", "object": "model"}]}, {})],
            lambda: ai.list_models(cfg))
        method, url, hdrs, body, _t = fake.calls[0]
        check("model list is GET /v1/models with the Bearer key",
              method == "GET" and url == "https://ai.mico360.com:5310/v1/models"
              and hdrs.get("authorization") == f"Bearer {KEY}", f"{method} {url}")
        check("model ids are read from data[].id",
              models == ["qwen2.5:0.5b", "llama3.1:latest"], models)

        # --- NUL characters (relay 2.6.30: 400) ---------------------------
        nul_msgs = [{"role": "system", "content": "Sys\x00tem"},
                    {"role": "user", "content": [
                        {"type": "text", "text": "H\x00e\x00l\x00l\x00o"},
                        "plain\x00part"]}]
        before = json.dumps(nul_msgs)
        fake, _t, err = run([(200, _ok_chat(), {})],
                            lambda: ai.chat(cfg, nul_msgs))
        sent = json.dumps(fake.calls[0][3]["messages"])
        check("no NUL character is sent", "\\u0000" not in sent and err is None, sent)
        check("text around a NUL is kept",
              fake.calls[0][3]["messages"][1]["content"][0]["text"] == "Hello"
              and fake.calls[0][3]["messages"][0]["content"] == "System")
        check("the caller's messages are not changed", json.dumps(nul_msgs) == before)

        # --- model substitution warning (§6) ------------------------------
        cap = _Capture()
        lg = logging.getLogger("mico360.ai")
        old_level = lg.level
        lg.setLevel(logging.DEBUG)
        lg.addHandler(cap)
        try:
            warn = ("Requested model 'llama3.1:latest' is unavailable; processing "
                    "on 'qwen2.5:0.5b' instead.")
            _f, text, err = run([(200, _ok_chat("OK", warning=warn), {})],
                                lambda: ai.chat(cfg, msgs))
        finally:
            lg.removeHandler(cap)
            lg.setLevel(old_level)
        check("a substitution still returns the answer", text == "OK", repr(text))
        check("the substitution warning is logged with the model that ran",
              any(warn in r and "qwen2.5:0.5b" in r for r in cap.records), cap.records)

        # --- errors (§8) ---------------------------------------------------
        fake, _t, err = run([(403, {"error": {
            "message": "This key may not use model 'llama3.1:latest'.",
            "type": "permission_error", "code": None}}, {})],
            lambda: ai.chat(cfg, msgs))
        check("403 names capability or model, with the server's reason",
              err is not None and err.status == 403 and "or model" in str(err)
              and "may not use model" in str(err), str(err))
        check("403 is not retried", len(fake.calls) == 1, len(fake.calls))

        _f, _t, err = run([(413, {"error": {
            "message": "The conversation is over 32,000 characters.",
            "type": "invalid_request_error", "code": None}}, {})],
            lambda: ai.chat(cfg, msgs))
        check("413 says there is too much text",
              err is not None and "Too much text" in str(err)
              and "32,000" in str(err), str(err))

        fake, _t, err = run([(429, {"error": {"message": "Quota exceeded: requests per minute.",
                                              "type": "rate_limit_exceeded", "code": None}},
                              {"Retry-After": "45"})],
                            lambda: ai.chat(cfg, msgs))
        check("429 with a long Retry-After is not retried in a loop",
              len(fake.calls) == 1, len(fake.calls))
        check("429 tells the user how long to wait",
              err is not None and "about 45 seconds" in str(err)
              and "Quota exceeded" in str(err), str(err))

        fake, text, err = run([(429, {"error": {"message": "Concurrency limit."}},
                                {"Retry-After": "1"}), (200, _ok_chat(), {})],
                              lambda: ai.chat(cfg, msgs))
        check("429 with a short Retry-After (concurrency) is retried",
              len(fake.calls) == 2 and text == "Paris.", (len(fake.calls), text, err))

        fake, _t, err = run([(503, {"error": {
            "message": "No connected node provides the 'Chat' capability. Check "
                       "that a node advertising it is online and up to date.",
            "type": "server_error", "code": None}}, {"Retry-After": "30"})],
            lambda: ai.chat(cfg, msgs))
        check("503 with Retry-After 30 is not retried, and says when to retry",
              len(fake.calls) == 1 and err is not None
              and "about 30 seconds" in str(err)
              and "No connected node provides the" in str(err), str(err))

        _f, _t, err = run([(503, {"error": {
            "message": "Requested model 'gemma4:26b' is currently unavailable. "
                       "No alternative model is available.",
            "type": "server_error", "code": None}}, {})],
            lambda: ai.chat(cfg, msgs))
        check("503 without Retry-After gives the server's reason, no wait time",
              err is not None and "currently unavailable" in str(err)
              and "Try again in" not in str(err)
              and "No AI node is free" not in str(err), str(err))

        fake, _t, err = run([(502, {"error": {"message": "The job failed on the node.",
                                              "type": "server_error", "code": None}},
                              {"X-Mico-Correlation-Id": "REQ-AB021E67001B"})],
                            lambda: ai.chat(cfg, msgs))
        check("502 is not retried", len(fake.calls) == 1, len(fake.calls))
        check("502 carries the correlation id as a reference",
              err is not None and "Reference: REQ-AB021E67001B" in str(err), str(err))

        fake, _t, err = run([(504, {"error": {
            "message": "The request did not complete within 300 seconds (job J1, "
                       "correlation id REQ-1).", "type": "timeout", "code": None}},
            {"X-Mico-Correlation-Id": "REQ-1"})],
            lambda: ai.chat(cfg, msgs))
        check("504 is not retried", len(fake.calls) == 1, len(fake.calls))
        check("504 explains the wait ended, without repeating an id already given",
              err is not None and "gave up waiting" in str(err)
              and "Reference:" not in str(err), str(err))

        _f, _t, err = run([(500, {"error": "Internal server error.",
                                  "correlationId": "REQ-9"},
                            {"X-Mico-Correlation-Id": "REQ-9"})],
                          lambda: ai.chat(cfg, msgs))
        check("the native {'error': '…'} envelope is read too",
              err is not None and "Internal server error." in str(err)
              and "Reference: REQ-9" in str(err), str(err))

        _f, _t, err = run([(502, b"", {"X-Mico-Correlation-Id": "bad id <script>"})],
                          lambda: ai.chat(cfg, msgs))
        check("a malformed correlation id is not echoed",
              err is not None and "script" not in str(err), str(err))

        _f, _t, err = run([(404, {"error": {
            "message": "No endpoint at '/chat/completions'.", "type": "invalid_request_error",
            "code": "wrong_base_url"}}, {})], lambda: ai.list_models(cfg))
        check("404 wrong_base_url points at the /v1 base URL",
              err is not None and "/v1" in str(err) and "No endpoint at" in str(err),
              str(err))

        # --- model list ----------------------------------------------------
        fake, (ok, msg), _e = run([(200, {"object": "list", "data": []}, {})],
                                  lambda: ai.test_connection(cfg))
        check("an empty model list is reported as connected, not a bad key",
              ok and "offers no models" in msg and "to this key" not in msg
              and "no AI node may be online" in msg, msg)

        # --- timeouts (§7) -------------------------------------------------
        check("DEFAULT_TIMEOUT is at least 120 s", ai.DEFAULT_TIMEOUT >= 120)
        check("LONG_TIMEOUT is at least 180 s", ai.LONG_TIMEOUT >= 180)
        lines = ["Tota1 due", "Thank you"]
        reply = "1\tTotal due\n2\tThank you"
        fake, got, err = run([(200, _ok_chat(reply), {})],
                             lambda: ocr_ai._correct_chunk(cfg, lines))
        check("an OCR clean-up batch waits LONG_TIMEOUT (long output)",
              fake.calls and fake.calls[0][4] == ai.LONG_TIMEOUT
              and got == ["Total due", "Thank you"], (fake.calls[0][4], got, err))

        # --- saved keys still load (dpapi:/b64:, ai_key_origin) ------------
        from mico360.config import settings
        b64 = "b64:" + __import__("base64").b64encode(KEY.encode()).decode()
        check("a 'b64:' key still unseals", ai.unseal_key(b64) == KEY)
        sealed = ai.seal_key(KEY)
        check("a freshly sealed key unseals",
              sealed.startswith(("dpapi:", "b64:")) and ai.unseal_key(sealed) == KEY,
              sealed[:6])
        ai.save_config(ai.AiConfig(enabled=True, source=ai.SOURCE_SYSTEM,
                                   model="qwen2.5:0.5b"), api_key=KEY)
        check("the key is bound to the System AI origin",
              settings.ai_key_origin == "https://ai.mico360.com:5310",
              settings.ai_key_origin)
        check("load_config returns the saved key", ai.load_config().api_key == KEY)
        settings.ai_key_origin = "http://ai.mico360.com:5310"     # pre-TLS binding
        check("a key bound to the old http:// System AI still loads",
              ai.load_config().api_key == KEY
              and settings.ai_key_origin == "https://ai.mico360.com:5310")
    finally:
        ai._opener = orig_opener
        ai.time.sleep = orig_sleep

    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED: {', '.join(failures)}")
        return 1
    print("AI API conformance checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
