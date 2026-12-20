"""Local diagram description: Qwen3.5-4B (Q4_K_M + F16 image encoder) run by llama.cpp's
``llama-server`` (optional "diagram-reading" component; "diagram-reading-cuda" adds NVIDIA
acceleration).

- The helper is a hidden child process bound to 127.0.0.1 on a random port (src/llama_server.py),
  started on the first image, kept for ``diagram_idle_unload_minutes`` (5) after the last one,
  then stopped (frees ~4 GB).
- Images are downscaled to 768 px on the long edge (the measured sweet spot).
- The model answers with a ``Summary:`` line and one ``Source -> Target (label)`` line per arrow;
  ``spoken_description`` turns that into natural speech: the summary first, then the connections.
- GPU: the CUDA build is used only when installed, not disabled, verified (``CUDA0`` in
  ``--list-devices`` and VRAM rising after the model loads) and not pinned to the CPU by the
  self-test (src/diagram_selftest.py; re-run automatically after an NVIDIA driver change).
  Anything else falls back to the CPU build and is logged. Vulkan and integrated GPUs are never used.
"""

import base64
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from src.llama_server import CREATE_NO_WINDOW, LlamaServer

COMPONENT_DIAGRAM = "diagram-reading"
COMPONENT_DIAGRAM_CUDA = "diagram-reading-cuda"
MODEL_QWEN = "qwen3.5-4b-q4km"
RUNTIME_CPU = "llama-cpp-b13465-cpu"
RUNTIME_CUDA = "llama-cpp-b13465-cuda124"

INPUT_EDGE = 768  # classification, diagrams, photos on CPU (measured sweet spot)
TEXT_EDGE = 1024  # text images & GPU high-res diagrams: more detail for small labels
MAX_TOKENS = 650
TEXT_MAX_TOKENS = 900  # a whole flyer / e-mail transcription
CTX_SIZE = 12288
IMAGE_MAX_TOKENS = 4096  # llama-server caps image tokens at 2116 by default; 1024 px needs more
START_TIMEOUT_S = 90.0  # first load reads 3.4 GB from disk
REQUEST_TIMEOUT_S = 120.0
MIN_VRAM_RISE_MB = 1000  # the 4B weights + encoder take ~4 GB of VRAM

PROMPT = (
    "Describe this image for a blind listener. Start with one line 'Summary:' giving one or two sentences: "
    "what kind of image it is and its main flow. If it is a diagram, then write 'Connections:' and list every "
    "arrow on its own line exactly as 'Source -> Target (arrow label)', using the exact text written in the "
    "blocks; omit the parentheses if the arrow has no label. Only list arrows you can actually see. "
    "If it is a photo, give the summary and one more sentence instead."
)

# One prompt that classifies the image and then describes or transcribes it (measured: 18/18 images
# classified right; text images are then transcribed again with the OCR hint, see describe_image).
COMBINED_PROMPT = (
    "First decide what kind of image this is and write exactly one of these on the first line: "
    "'TYPE: TEXT' (mostly text: a flyer, announcement, poster, document, letter, chat or e-mail screenshot, "
    "table or schedule), 'TYPE: DIAGRAM' (blocks or shapes connected by arrows or lines: flowchart, block "
    "diagram, radial/spoke diagram, context diagram, architecture, process), or 'TYPE: PHOTO' (anything else).\n"
    "If TEXT: transcribe ALL the text exactly as written, in natural reading order (right-to-left for Hebrew; "
    "the title first, then the body, top to bottom; table rows one per line), one line per line of text. Keep "
    "dates, times, places, names, phone numbers, e-mail addresses and links exactly as written. Do not translate "
    "and do not describe fonts or colours. If there is a meaningful picture, add a last line 'VISUAL:' with at "
    "most one short sentence about it, in English.\n"
    "If DIAGRAM: write one line 'Summary:' with one to three sentences in English: include the diagram's title "
    "(if any), what kind of diagram it is, its main groups or components, and its overall flow. Then write "
    "'Connections:' and list every distinct arrow or connection once on its own line as "
    "'Source -> Target (arrow label)', paying close attention to arrow direction and using the exact text written "
    "in each block in its original language. Omit the parentheses completely when an arrow has no label (never "
    "write 'no label'). Only list arrows you can actually see.\n"
    "If PHOTO: write one line 'Summary:' with one or two sentences in English describing it."
)

# Added for pictures smaller than UPSCALE_BELOW (thumbnails, e.g. Google Images results): they are
# enlarged before describing, and the model is told so (measured on 250 px thumbnails: never just
# the TYPE line, and a little more detail on tables and photos).
SMALL_HINT = (
    "\nThis picture is a small, low-resolution thumbnail that was enlarged: it may be blurry. Describe what you "
    "can see anyway (at least one sentence); never answer with the TYPE line alone."
)

OCR_HINT = (
    "\nAn OCR program already read the text in this image (it may contain mistakes, missing words or a wrong "
    "order, especially on busy backgrounds):\n<<<\n{ocr}\n>>>\nIf the image is TEXT, use the OCR text to get "
    "the exact characters, numbers and links, but correct its mistakes and its order by looking at the image."
)

ARROW_SPLIT = re.compile(r"\s*(?:-->|->|→|=>)\s*")
PLACEHOLDER_LABELS = frozenset({"no label", "none", "unlabeled", "unlabelled", "n/a", "arrow label"})


# ------------------------------------------------------------------ output -> speech
@dataclass
class ParsedDescription:
    summary: str
    connections: List[Tuple[str, str, str]]  # (source, target, label)
    extra: str = ""

    @property
    def kind(self) -> str:
        return "diagram" if self.connections else "image"


def _clean(text: str) -> str:
    text = re.sub(r"[*_#`]+", "", text)
    return " ".join(text.split()).strip(" -")


def final_answer(raw: str) -> str:
    """With reasoning turned off, Qwen3.5 usually writes its answer, a stray '</think>', and the
    same answer again (measured in 45 of 46 replies): keep one copy."""
    text = re.sub(r"(?is)<think>.*?</think>", "", raw or "")
    if "</think>" in text:
        tail = text.rsplit("</think>", 1)[1].strip()
        text = tail or text.split("</think>", 1)[0]
    return text.strip()


@dataclass
class CombinedResult:
    kind: str  # "text", "diagram" or "image"
    parsed: Optional[ParsedDescription] = None  # diagrams and photos
    text_lines: List[str] = field(default_factory=list)  # text images, in reading order
    visual: str = ""  # text images: one sentence about a picture, if any


TYPE_RE = re.compile(r"^\s*\**\s*TYPE\s*:\s*\**\s*(TEXT|DIAGRAM|PHOTO)\b", re.I | re.M)


def parse_combined(raw: str) -> CombinedResult:
    """Parse a COMBINED_PROMPT answer: the TYPE line, then a transcription (TEXT) or a
    Summary/Connections description (DIAGRAM, PHOTO). No TYPE line: treated as before."""
    text = final_answer(raw)
    m = TYPE_RE.search(text)
    kind = m.group(1).upper() if m else ""
    body = (text[:m.start()] + text[m.end():]).strip() if m else text
    if kind == "TEXT":
        lines, visual = [], ""
        for line in body.splitlines():
            stripped = line.strip().strip("*").strip()
            if not stripped:
                continue
            if stripped.upper().startswith("VISUAL:"):
                visual = stripped.split(":", 1)[1].strip()
                continue
            lines.append(stripped)
        return CombinedResult("text", text_lines=lines, visual=visual)
    # A one-sentence note about a picture belongs to text images only (the model sometimes adds it).
    body = "\n".join(l for l in body.splitlines() if not l.strip().strip("*").upper().startswith("VISUAL:"))
    parsed = parse_model_output(body)
    if kind == "PHOTO":
        parsed.connections = []
    return CombinedResult(parsed.kind, parsed=parsed)


def parse_model_output(raw: str) -> ParsedDescription:
    text = final_answer(raw)
    text = TYPE_RE.sub("", text).strip()
    summary_parts: List[str] = []
    extra_parts: List[str] = []
    connections: List[Tuple[str, str, str]] = []
    in_connections = False
    for line in text.splitlines():
        stripped = line.strip().lstrip("-*• \t").strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith("summary:"):
            summary_parts.append(stripped[len("summary:"):])
            continue
        if low.rstrip(":") == "connections" or low.startswith("connections:"):
            in_connections = True
            rest = stripped.split(":", 1)[1] if ":" in stripped else ""
            if not ARROW_SPLIT.search(rest):
                continue
            stripped = rest
        parts = [p for p in ARROW_SPLIT.split(stripped) if p.strip()]
        if len(parts) >= 2:
            # "A -> B (label)", also chains "A -> B -> C"
            for src, dst in zip(parts, parts[1:]):
                label = ""
                m = re.search(r"\(([^()]*)\)\s*$", dst)
                if m:
                    label, dst = m.group(1), dst[: m.start()]
                src = re.sub(r"\([^()]*\)\s*$", "", src)
                clean_label = _clean(label)
                if clean_label.lower() in PLACEHOLDER_LABELS:
                    clean_label = ""
                connections.append((_clean(src), _clean(dst), clean_label))
            continue
        if in_connections:
            continue  # stray text inside the list
        (summary_parts if not summary_parts else extra_parts).append(stripped)
    summary = _clean(" ".join(summary_parts))
    extra = _clean(" ".join(extra_parts))
    if not summary and extra:
        summary, extra = extra, ""
    seen, unique = set(), []
    for c in connections:
        if c[0] and c[1] and c not in seen:
            seen.add(c)
            unique.append(c)
    return ParsedDescription(summary, unique, extra)


def _sentence(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!?" else text + "."


def spoken_connections(connections: List[Tuple[str, str, str]]) -> str:
    out = []
    for src, dst, label in connections:
        phrase = f"{src} leads to {dst}"
        if label:
            phrase += f", labeled {label}"
        out.append(_sentence(phrase))
    return " ".join(out)


def spoken_description(parsed: ParsedDescription) -> Tuple[str, str]:
    """(summary, details) to be spoken after "Diagram." / "Image."."""
    summary = _sentence(parsed.summary) if parsed.summary else ""
    if parsed.connections:
        details = "Connections: " + spoken_connections(parsed.connections)
    else:
        details = _sentence(parsed.extra) if parsed.extra else ""
    return summary, details


# ------------------------------------------------------------------ image + request
def image_request_content(media_type: str, data: bytes, prompt: str = PROMPT) -> list:
    b64 = base64.b64encode(data).decode("ascii")
    return [
        {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{b64}"}},
        {"type": "text", "text": prompt},
    ]


def response_text(response: Dict) -> str:
    try:
        return response["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


def list_devices_output(exe: str, timeout: float = 30.0) -> str:
    try:
        out = subprocess.run([exe, "--list-devices"], capture_output=True, text=True, timeout=timeout,
                             creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL, cwd=os.path.dirname(exe))
        return (out.stdout or "") + (out.stderr or "")
    except Exception as e:
        logging.warning(f"llama-server --list-devices failed: {e!r}")
        return ""


# ------------------------------------------------------------------ runtime
@dataclass
class DiagramPaths:
    model: str
    mmproj: str
    cpu_exe: str
    cuda_exe: Optional[str] = None


def find_paths(models) -> Optional[DiagramPaths]:
    """Installed files of the diagram component (None when not installed). Only the model and
    its runtime are required: the Tesseract hint (src/text_ocr.py) is optional, so a copy
    installed before it was added keeps describing images."""
    model_dir = models.model_dir(MODEL_QWEN)
    cpu_dir = models.model_dir(RUNTIME_CPU)
    if not model_dir or not cpu_dir:
        return None
    spec = models.model_spec(MODEL_QWEN)
    gguf = os.path.join(model_dir, spec.runtime_files[0])
    mmproj = os.path.join(model_dir, spec.runtime_files[1])
    cuda_dir = models.model_dir(RUNTIME_CUDA) if models.is_component_installed(COMPONENT_DIAGRAM_CUDA) else None
    return DiagramPaths(gguf, mmproj, os.path.join(cpu_dir, "llama-server.exe"),
                        os.path.join(cuda_dir, "llama-server.exe") if cuda_dir else None)


class DescribeCancelled(Exception):
    pass


class DiagramModel:
    """Owns the llama-server helper(s) for diagram descriptions. Thread-safe; one request at a time."""

    def __init__(
        self,
        paths: DiagramPaths,
        data_root: str,
        device_pref: str = "auto",
        threads: int = 0,
        idle_seconds: float = 300.0,
        server_factory: Optional[Callable[..., LlamaServer]] = None,
        list_devices: Callable[[str], str] = list_devices_output,
        vram_used: Optional[Callable[[], Optional[int]]] = None,
        driver_version: Optional[Callable[[], str]] = None,
        selftest: Optional[Callable[["DiagramModel"], bool]] = None,
    ):
        self.paths = paths
        self.data_root = data_root
        self.device_pref = device_pref
        self.threads = threads or max(1, min(8, (os.cpu_count() or 8) // 2))
        self.idle_seconds = idle_seconds
        self._server_factory = server_factory or LlamaServer
        self._list_devices = list_devices
        if vram_used is None:
            from src.gpu import vram_used_mb as vram_used
        self._vram_used = vram_used
        if driver_version is None:
            def driver_version() -> str:
                from src.gpu import query_nvidia

                info = query_nvidia()
                return info.driver_version if info else ""
        self._driver_version = driver_version
        self._selftest = selftest
        self.server: Optional[LlamaServer] = None
        self.device = ""
        self._lock = threading.RLock()
        self._idle_timer: Optional[threading.Timer] = None
        self.events: List[str] = []  # what happened (for logs and tests)

    # ---- server management
    def _make_server(self, device: str) -> LlamaServer:
        exe = self.paths.cuda_exe if device == "cuda" else self.paths.cpu_exe
        extra = ["--mmproj", self.paths.mmproj, "--reasoning-budget", "0", "--no-ui",
                 "--image-max-tokens", str(IMAGE_MAX_TOKENS)]
        extra += ["-ngl", "99", "--device", "CUDA0"] if device == "cuda" else ["-ngl", "0"]
        log = os.path.join(self.data_root, "diagram", f"llama_server_{device}.log")
        os.makedirs(os.path.dirname(log), exist_ok=True)
        return self._server_factory(
            [exe, "-m", self.paths.model], threads=self.threads, ctx_size=CTX_SIZE,
            extra_args=extra, name=f"Diagram model ({device.upper()})", log_name=log,
            cancel_error=DescribeCancelled,
        )

    def _start(self, device: str, cancelled: Callable[[], bool]) -> Optional[LlamaServer]:
        server = self._make_server(device)
        server.start()
        if not server.wait_ready(START_TIMEOUT_S, cancelled):
            server.stop()
            self.events.append(f"{device}: did not start")
            logging.error(f"Diagram model ({device}) did not become ready.")
            return None
        return server

    def _cuda_candidate(self) -> bool:
        if self.device_pref == "cpu" or not self.paths.cuda_exe or not os.path.isfile(self.paths.cuda_exe):
            return False
        from src.diagram_selftest import load_record

        rec = load_record(self.data_root)
        if rec and rec.get("device") == "cpu" and rec.get("pinned") and rec.get("driver") == self._driver_version():
            self.events.append("cuda: pinned to CPU by the self-test")
            logging.info("Diagram model: the self-test pinned the CPU for this NVIDIA driver; using the CPU build.")
            return False
        return True

    def _start_verified_cuda(self, cancelled: Callable[[], bool]) -> Optional[LlamaServer]:
        devices = self._list_devices(self.paths.cuda_exe)
        if "CUDA0" not in devices:
            self.events.append("cuda: CUDA0 missing from --list-devices")
            logging.warning("Diagram model: the CUDA build does not see a CUDA device (CUDA0); using the CPU build.")
            return None
        before = self._vram_used()
        server = self._start("cuda", cancelled)
        if server is None:
            return None
        after = self._vram_used()
        if before is None or after is None or after - before < MIN_VRAM_RISE_MB:
            server.stop()
            self.events.append(f"cuda: VRAM did not rise ({before} -> {after} MB)")
            logging.warning(f"Diagram model: GPU memory did not rise after loading ({before} -> {after} MB); "
                            "the GPU is not really used. Relaunching the CPU build.")
            return None
        self.events.append(f"cuda: verified (VRAM {before} -> {after} MB)")
        logging.info(f"Diagram model: NVIDIA GPU verified (VRAM {before} -> {after} MB).")
        return server

    def ensure_server(self, cancelled: Callable[[], bool] = lambda: False) -> LlamaServer:
        with self._lock:
            if self.server is not None and self.server.is_running():
                return self.server
            self.server = None
            if self._cuda_candidate():
                server = self._start_verified_cuda(cancelled)
                if server is not None:
                    self.server, self.device = server, "cuda"
                    if self._selftest is not None and not self._selftest(self):
                        # The GPU produced wrong output: pinned to the CPU by the self-test.
                        self.stop()
                        self.events.append("cuda: self-test failed, using the CPU")
            if self.server is None:
                server = self._start("cpu", cancelled)
                if server is None:
                    raise RuntimeError("the diagram model could not be started")
                self.server, self.device = server, "cpu"
            return self.server

    # ---- describing
    def describe_raw(self, media_type: str, data: bytes, cancelled: Callable[[], bool] = lambda: False,
                     prompt: str = PROMPT, max_tokens: int = MAX_TOKENS, stop: Optional[List[str]] = None) -> str:
        with self._lock:
            self._cancel_idle_timer()
            try:
                server = self.ensure_server(cancelled)
                t0 = time.perf_counter()
                response = server.chat(image_request_content(media_type, data, prompt), timeout=REQUEST_TIMEOUT_S,
                                       max_tokens=max_tokens, cancelled=cancelled, stop=stop)
                logging.info(f"Diagram model ({self.device}) answered in {time.perf_counter() - t0:.1f}s.")
                return response_text(response)
            finally:
                self._arm_idle_timer()

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_idle_timer(self) -> None:
        self._cancel_idle_timer()
        if self.idle_seconds > 0:
            self._idle_timer = threading.Timer(self.idle_seconds, self._idle_stop)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def _idle_stop(self) -> None:
        if self._lock.acquire(blocking=False):
            try:
                logging.info("Diagram model idle: stopping the helper to free memory.")
                self.stop()
            finally:
                self._lock.release()

    def stop(self) -> None:
        with self._lock:
            self._cancel_idle_timer()
            if self.server is not None:
                self.server.stop()
            self.server = None
            self.device = ""
