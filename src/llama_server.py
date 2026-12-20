"""A hidden llama.cpp ``llama-server`` child process, reachable ONLY on the loopback interface.

Shared by the optional TranslateGemma translator (src/gemma_translator.py) and the optional local
diagram reader (src/diagram_model.py).

NETWORK NOTE (why this module, and only this module, imports `socket` / `http.client`):
llama.cpp runs as a separate helper process (its Python bindings need AVX-512 and crash on many
CPUs). The app talks to that helper over HTTP on the LOOPBACK interface only: the server is bound
to 127.0.0.1 on a random free port, started with --offline (llama.cpp then refuses any network
access of its own) and a random per-launch API key, so nothing outside this computer can reach it
and nothing leaves the computer. tests/test_offline_guarantee.py blocks every connection except
loopback to a running helper's own port (registered in LOOPBACK_PORTS while the helper runs).

Every helper is hidden (no console window), placed in a Windows Job Object so it dies with the
app even if the app is killed, and stopped when idle and on app exit.
"""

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

from src.translation import TranslationCancelled

LOOPBACK_HOST = "127.0.0.1"
# Ports of helper processes currently running (read by the offline-guarantee test).
LOOPBACK_PORTS: set = set()

CREATE_NO_WINDOW = 0x08000000


def find_free_loopback_port() -> int:
    """Ask the OS for a free port on 127.0.0.1 (bind only; no connection is made)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((LOOPBACK_HOST, 0))
        return s.getsockname()[1]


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
        extra_args: Sequence[str] = (),
        name: str = "TranslateGemma",
        log_name: str = "read_aloud_llama_server.log",
        cancel_error: type = TranslationCancelled,
        env: Optional[Dict[str, str]] = None,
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
        self.extra_args = list(extra_args)
        self.name = name
        self.log_name = log_name
        self.cancel_error = cancel_error
        self.env = env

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
            ] + self.extra_args
            log_path = os.path.join(os.environ.get("TEMP", "."), self.log_name)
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
                **({"env": self.env} if self.env is not None else {}),
            )
            if self._job is None:
                self._job = _KillOnCloseJob()
            self._job.assign(self.proc)
            self._ready = False
            LOOPBACK_PORTS.add(self.port)
            logging.info(f"{self.name} helper started (pid {self.proc.pid}, 127.0.0.1:{self.port}, model {self.command[2] if len(self.command) > 2 else '?'}).")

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
                raise self.cancel_error()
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

        threading.Thread(target=watch, daemon=True, name=f"{self.name}RequestWatch").start()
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
            raise self.cancel_error()
        if why:
            raise TimeoutError(f"{self.name} request exceeded {timeout:.0f}s")
        return "".join(parts)

    def chat(self, content: list, timeout: float, max_tokens: int = 450,
             cancelled: Callable[[], bool] = lambda: False, stop: Optional[List[str]] = None) -> Dict:
        """OpenAI-style /v1/chat/completions (used for image + text requests). Greedy decoding.
        Cancellation and the deadline close the connection, which makes llama-server stop.
        Returns the parsed JSON response."""
        deadline = time.monotonic() + timeout
        conn = http.client.HTTPConnection(LOOPBACK_HOST, self.port, timeout=timeout)
        done = threading.Event()
        why: List[str] = []

        def watch() -> None:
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

        threading.Thread(target=watch, daemon=True, name=f"{self.name}ChatWatch").start()
        try:
            request = {"messages": [{"role": "user", "content": content}], "temperature": 0,
                       "repeat_penalty": 1.1, "max_tokens": max_tokens, "cache_prompt": False}
            if stop:
                request["stop"] = list(stop)
            body = json.dumps(request).encode("utf-8")
            conn.request("POST", "/v1/chat/completions", body=body, headers={
                "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"llama-server returned HTTP {resp.status}")
            result = json.loads(raw)
        except (OSError, http.client.HTTPException, ValueError) as e:
            if not why:
                raise
            result = None
        finally:
            done.set()
            conn.close()
        if cancelled() or (why and why[0] == "cancelled"):
            raise self.cancel_error()
        if why:
            raise TimeoutError(f"{self.name} request exceeded {timeout:.0f}s")
        return result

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
                logging.info(f"{self.name} helper stopped.")
            if self._log_file not in (None, subprocess.DEVNULL):
                try:
                    self._log_file.close()
                except Exception:
                    pass
            self._log_file = None
