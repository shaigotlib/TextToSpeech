"""A stand-in for llama-server used by the tests (no model): accepts the same command-line flags,
listens on --host/--port, requires the --api-key, answers /health and /completion.

The "translation" is "[he] עברית <source text>". Environment knobs:
  FAKE_LLAMA_START_DELAY: seconds before /health reports ready
  FAKE_LLAMA_DELAY: seconds to wait before answering each /completion
  FAKE_LLAMA_FAIL: if set, /completion returns HTTP 500
A source text containing "[slow]" streams one word per second (like a slow model) for ~10 s.
"""

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def arg(name, default=None):
    argv = sys.argv
    return argv[argv.index(name) + 1] if name in argv else default


HOST, PORT, KEY = arg("--host", "127.0.0.1"), int(arg("--port", "0")), arg("--api-key", "")
STARTED = time.monotonic()
START_DELAY = float(os.environ.get("FAKE_LLAMA_START_DELAY", "0"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            ready = time.monotonic() - STARTED >= START_DELAY
            self._send(200 if ready else 503, {"status": "ok" if ready else "loading"})
        else:
            self._send(404, {})

    def do_POST(self):
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self._send(401, {"error": "unauthorized"})
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        time.sleep(float(os.environ.get("FAKE_LLAMA_DELAY", "0")))
        if self.path == "/v1/chat/completions":
            # The diagram model: answers like Qwen3.5 does for the bundled test flowchart (the
            # image itself must arrive as a data: URI).
            content = body.get("messages", [{}])[0].get("content", [])
            has_image = any(c.get("type") == "image_url" and c["image_url"]["url"].startswith("data:image/")
                            for c in content if isinstance(c, dict))
            if os.environ.get("FAKE_LLAMA_FAIL") or not has_image:
                self._send(500, {"error": "boom"})
                return
            text = os.environ.get("FAKE_DIAGRAM_ANSWER") or (
                "Summary: A flowchart that reads user input, validates it and saves it, with retries.\n"
                "Connections:\nStart -> Read user input\nRead user input -> Input valid?\n"
                "Input valid? -> Show error (No)\nShow error -> Read user input\nInput valid? -> Save to database (Yes)\n"
                "Save to database -> Save OK?\nSave OK? -> Retry (No)\nRetry -> Save to database\nSave OK? -> End (Yes)\n")
            self._send(200, {"choices": [{"message": {"content": text}}]})
            return
        slow = "[slow]" in body.get("prompt", "")  # per request, independent of the process env
        if os.environ.get("FAKE_LLAMA_FAIL"):
            self._send(500, {"error": "boom"})
            return
        prompt = body.get("prompt", "")
        source = prompt.split("\n\n\n", 1)[-1].split("<end_of_turn>", 1)[0].strip()
        text = f"[he] עברית {source}\n"
        if slow:
            text = f"[he] עברית {source} " + "מילה " * 10
        if not body.get("stream"):
            if slow:
                time.sleep(10)
            self._send(200, {"content": text})
            return
        # Server-Sent Events, one word per event, like llama-server's streaming mode.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for i, word in enumerate(text.split(" ")):
            piece = word if i == 0 else " " + word
            self.wfile.write(b"data: " + json.dumps({"content": piece, "stop": False}).encode("utf-8") + b"\n\n")
            self.wfile.flush()
            if slow:
                time.sleep(1.0)
        self.wfile.write(b"data: " + json.dumps({"content": "", "stop": True}).encode("utf-8") + b"\n\n")


if __name__ == "__main__":
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
