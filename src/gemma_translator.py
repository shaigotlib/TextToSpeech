"""Optional higher-quality English -> Hebrew translator: TranslateGemma-4B (GGUF) run by a
llama.cpp `llama-server` child process. Installed only if the user chose the optional
"translation-gemma" component; Hebrew -> English always stays on Opus-MT.

NETWORK NOTE (why this module, and only this module, imports `socket` / `http.client`):
llama.cpp's CPU runtime is used as a separate helper process because the Python bindings need
AVX-512 and crash on many CPUs. The app talks to that helper over HTTP on the LOOPBACK interface
only: the server is bound to 127.0.0.1 on a random free port, started with --offline (llama.cpp
then refuses any network access of its own) and a random per-launch API key, so nothing outside
this computer can reach it and nothing leaves the computer. No other network use exists in the
app; tests/test_offline_guarantee.py blocks every connection except loopback to this helper's
own port (registered in LOOPBACK_PORTS while the helper runs).

Lifecycle: started lazily on the first English -> Hebrew Ctrl+Alt+T, hidden (no console window),
placed in a Windows Job Object so it dies with the app even if the app is killed, stopped after
the translation service's idle timeout, and on app exit.
"""

import atexit
import http.client
import json
import logging
import os
import secrets
import socket
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence

from src.translation import TranslationCancelled, Translator

LOOPBACK_HOST = "127.0.0.1"
# Ports of helper processes currently running (read by the offline-guarantee test).
LOOPBACK_PORTS: set = set()

CREATE_NO_WINDOW = 0x08000000
LANG_NAMES = {"en": "English", "he": "Hebrew"}


def find_free_loopback_port() -> int:
    """Ask the OS for a free port on 127.0.0.1 (bind only; no connection is made)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((LOOPBACK_HOST, 0))
        return s.getsockname()[1]


def build_prompt(text: str, source: str, target: str) -> str:
    """TranslateGemma's official prompt in the Gemma chat template."""
    s, t = LANG_NAMES[source], LANG_NAMES[target]
    instruction = (
        f"You are a professional {s} ({source}) to {t} ({target}) translator. Your goal is to accurately convey "
        f"the meaning and nuances of the original {s} text while adhering to {t} grammar, vocabulary, and cultural "
        f"sensitivities. Produce only the {t} translation, without any additional explanations or commentary. "
        f"Please translate the following {s} text into {t}:\n\n\n{text}"
    )
    return f"<start_of_turn>user\n{instruction}<end_of_turn>\n<start_of_turn>model\n"


class _KillOnCloseJob:
    """Windows Job Object that terminates its processes when the app's handle closes (also when
    the app is force-killed), so a 4.6 GB helper can never be orphaned."""

    def __init__(self):
        self.handle = None
        try:
            import win32job

            job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
            self.handle = job
        except Exception as e:
            logging.debug(f"Job object unavailable: {e!r}")

    def assign(self, proc: subprocess.Popen) -> None:
        if self.handle is None:
            return
        try:
            import win32api
            import win32con
            import win32job

            h = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, proc.pid)
            win32job.AssignProcessToJobObject(self.handle, h)
            win32api.CloseHandle(h)
        except Exception as e:
            logging.debug(f"Could not assign helper to job object: {e!r}")


class LlamaServer:
    """A hidden llama-server child process bound to 127.0.0.1 on a random free port."""

    def __init__(
        self,
        command: Sequence[str],
        threads: int,
        ctx_size: int = 2048,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        port_finder: Callable[[], int] = find_free_loopback_port,
    ):
        self.command = list(command)  # [llama-server.exe, -m, model.gguf] (or a test fake)
        self.threads = threads
        self.ctx_size = ctx_size
        self._popen = popen
        self._port_finder = port_finder
        self.proc: Optional[subprocess.Popen] = None
        self.port: Optional[int] = None
        self.api_key = ""
        self._lock = threading.Lock()
        self._ready = False
        self._job = None
        self._log_file = None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        with self._lock:
            if self.is_running():
                return
            self.port = self._port_finder()
            self.api_key = secrets.token_hex(16)
            args = self.command + [
                "--host", LOOPBACK_HOST, "--port", str(self.port),
                "-t", str(self.threads), "-c", str(self.ctx_size), "-np", "1",
                "--offline", "--api-key", self.api_key,
            ]
            log_path = os.path.join(os.environ.get("TEMP", "."), "read_aloud_llama_server.log")
            try:
                self._log_file = open(log_path, "w", encoding="utf-8", errors="replace")
            except OSError:
                self._log_file = subprocess.DEVNULL
            self.proc = self._popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW,
                close_fds=True,
            )
            if self._job is None:
                self._job = _KillOnCloseJob()
            self._job.assign(self.proc)
            self._ready = False
            LOOPBACK_PORTS.add(self.port)
            logging.info(f"TranslateGemma helper started (pid {self.proc.pid}, 127.0.0.1:{self.port}, model {self.command[2] if len(self.command) > 2 else '?'}).")

    def _request(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 10.0):
        conn = http.client.HTTPConnection(LOOPBACK_HOST, self.port, timeout=timeout)
        try:
            headers = {"Authorization": f"Bearer {self.api_key}"}
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def wait_ready(self, timeout: float, cancelled: Callable[[], bool] = lambda: False) -> bool:
        if self._ready:
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancelled():
                raise TranslationCancelled()
            if not self.is_running():
                return False
            try:
                status, _ = self._request("GET", "/health", timeout=1.0)
                if status == 200:
                    self._ready = True
                    return True
            except OSError:
                pass
            time.sleep(0.1)
        return False

    def complete(self, prompt: str, timeout: float, max_tokens: int = 512,
                 cancelled: Callable[[], bool] = lambda: False) -> str:
        """Generate with streaming, so a cancelled read can abort the request: closing the
        connection makes llama-server stop generating (it serves one request at a time, so an
        abandoned sentence would otherwise delay the next read). Raises TimeoutError past
        `timeout` seconds and TranslationCancelled when `cancelled()` becomes true."""
        deadline = time.monotonic() + timeout
        conn = http.client.HTTPConnection(LOOPBACK_HOST, self.port, timeout=timeout)
        done = threading.Event()
        why: List[str] = []

        def watch() -> None:
            # Reads block (a timed-out socket file cannot be read again), so cancellation and
            # the deadline are enforced by shutting the socket down from this watcher.
            while not done.wait(0.05):
                reason = "cancelled" if cancelled() else ("timeout" if time.monotonic() > deadline else "")
                if reason:
                    why.append(reason)
                    try:
                        if conn.sock is not None:
                            conn.sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return

        threading.Thread(target=watch, daemon=True, name="GemmaRequestWatch").start()
        try:
            body = json.dumps({"prompt": prompt, "n_predict": max_tokens, "temperature": 0,
                               "stop": ["<end_of_turn>"], "cache_prompt": True, "stream": True}).encode("utf-8")
            conn.request("POST", "/completion", body=body, headers={
                "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
            resp = conn.getresponse()
            if resp.status != 200:
                raise RuntimeError(f"llama-server returned HTTP {resp.status}")
            parts: List[str] = []
            while True:
                line = resp.readline()
                if why or not line:
                    break
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                event = json.loads(line[5:].strip() or b"{}")
                parts.append(event.get("content", ""))
                if event.get("stop"):
                    break
        except (OSError, http.client.HTTPException) as e:
            if not why:
                raise
            if isinstance(e, socket.timeout):
                why.append("timeout")
        finally:
            done.set()
            conn.close()
        if cancelled() or (why and why[0] == "cancelled"):
            raise TranslationCancelled()
        if why:
            raise TimeoutError(f"TranslateGemma sentence exceeded {timeout:.0f}s")
        return "".join(parts)

    def stop(self) -> None:
        with self._lock:
            proc, self.proc = self.proc, None
            if self.port in LOOPBACK_PORTS:
                LOOPBACK_PORTS.discard(self.port)
            self._ready = False
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                logging.info("TranslateGemma helper stopped.")
            if self._log_file not in (None, subprocess.DEVNULL):
                try:
                    self._log_file.close()
                except Exception:
                    pass
            self._log_file = None


class GemmaTranslator(Translator):
    """English -> Hebrew only. One request per sentence (so speech can start after the first)."""

    stream_batch_size = 1
    supports_cancel = True

    def __init__(self, server: LlamaServer, model_id: str, start_timeout: float = 15.0, sentence_timeout: float = 12.0):
        self.server = server
        self.model_id = model_id
        self.start_timeout = start_timeout
        self.sentence_timeout = sentence_timeout
        atexit.register(self.close)

    def directions(self) -> Sequence[str]:
        return ["en->he"]

    def translate_batch(self, sentences: Sequence[str], source: str, target: str,
                        cancelled: Callable[[], bool] = lambda: False) -> List[str]:
        if f"{source}->{target}" not in self.directions():
            raise ValueError(f"TranslateGemma is only used for en->he, not {source}->{target}")
        self.server.start()
        if not self.server.wait_ready(self.start_timeout, cancelled):
            running = self.server.is_running()
            if not running:
                self.server.stop()
            raise TimeoutError("TranslateGemma helper did not become ready" + ("" if running else " (it exited)"))
        out = []
        for s in sentences:
            out.append(self.server.complete(build_prompt(s, source, target), timeout=self.sentence_timeout,
                                            cancelled=cancelled).strip())
        return out

    def close(self) -> None:
        self.server.stop()
        try:
            atexit.unregister(self.close)  # re-created after each idle unload: don't accumulate
        except Exception:
            pass


def gemma_factory(models, settings: Optional[Dict] = None) -> Optional[Translator]:
    """Build the translator if the optional component is installed (and not disabled)."""
    from src.settings import load_settings

    settings = settings if settings is not None else load_settings()
    if not settings.get("translation_gemma_enabled", True):
        return None
    model_dir = models.model_dir("translategemma-4b-q4km")
    runtime_dir = models.model_dir("llama-cpp-b13171-cpu")
    if not model_dir or not runtime_dir:
        return None
    spec = models.model_spec("translategemma-4b-q4km")
    gguf = os.path.join(model_dir, spec.runtime_files[0])
    threads = int(settings.get("translation_gemma_threads") or max(1, min(8, (os.cpu_count() or 8) // 2)))
    server = LlamaServer([os.path.join(runtime_dir, "llama-server.exe"), "-m", gguf], threads=threads)
    return GemmaTranslator(
        server,
        model_id=f"translategemma-4b-q4km|{spec.version}",
        start_timeout=float(settings.get("translation_gemma_start_timeout_seconds", 15.0)),
        sentence_timeout=float(settings.get("translation_gemma_sentence_timeout_seconds", 12.0)),
    )
