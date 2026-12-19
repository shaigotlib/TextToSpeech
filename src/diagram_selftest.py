"""Self-test for the local diagram model: describe a bundled test flowchart and check the arrows
against the known answer.

Why: GPU back ends can produce numerically broken output without any error (measured: Vulkan's
image encoder invents and repeats edges; a CUDA build whose runtime DLLs vanished silently ran on
the CPU). So the install runs this test on each installed build (NVIDIA first, then CPU), and the
app re-runs it on the GPU after an NVIDIA driver change. If the GPU output fails and the CPU
passes, the CPU is pinned for that driver version.

Result: %LOCALAPPDATA%\\TextToSpeech\\diagram\\selftest.json (removed by the uninstaller), e.g.
    {"device": "cuda", "pinned": false, "driver": "566.07", "cuda": {...}, "cpu": {...}, "at": "..."}
"""

import datetime
import json
import logging
import os
import re
import time
from typing import Callable, Dict, List, Optional, Tuple

ASSET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "diagram_selftest.png")
RECORD_DIR = "diagram"
RECORD_FILE = "selftest.json"
SELFTEST_TIMEOUT_S = 180.0

# The bundled flowchart (Start -> Read user input -> Input valid? -> ...): nodes with accepted
# spellings, and its 9 arrows (with the Yes/No branch labels).
NODES: Dict[str, List[str]] = {
    "start": ["start"],
    "read": ["read user input", "user input", "read input"],
    "valid": ["input valid"],
    "err": ["show error"],
    "save": ["save to database", "save to db"],
    "ok": ["save ok", "save 0k"],
    "retry": ["retry"],
    "end": ["end"],
}
EDGES: List[Tuple[str, str, str]] = [
    ("start", "read", ""), ("read", "valid", ""), ("valid", "err", "no"), ("err", "read", ""),
    ("valid", "save", "yes"), ("save", "ok", ""), ("ok", "retry", "no"), ("retry", "save", ""),
    ("ok", "end", "yes"),
]
MIN_EDGES_FOUND = 8  # of 9; and no invented arrows between known blocks


def node_of(text: str) -> Optional[str]:
    t = text.lower()
    best = None
    for key, aliases in NODES.items():
        for a in aliases:
            if re.search(r"(?<![a-z])" + re.escape(a) + r"(?![a-z])", t) and (best is None or len(a) > best[1]):
                best = (key, len(a))
    return best[0] if best else None


def score_edges(connections: List[Tuple[str, str, str]]) -> Dict:
    truth = {(a, b): lab for a, b, lab in EDGES}
    found, invented, wrong_label = set(), [], []
    for src, dst, label in connections:
        a, b = node_of(src), node_of(dst)
        if not a or not b or a == b:
            continue
        if (a, b) in truth:
            found.add((a, b))
            want = truth[(a, b)]
            if want and want not in label.lower():
                wrong_label.append(f"{src} -> {dst} ({label})")
        else:
            invented.append(f"{src} -> {dst}")
    ok = len(found) >= MIN_EDGES_FOUND and not invented and not wrong_label
    return {"ok": ok, "edges_found": len(found), "edges_true": len(truth), "invented": invented, "wrong_labels": wrong_label}


def record_path(data_root: str) -> str:
    return os.path.join(data_root, RECORD_DIR, RECORD_FILE)


def load_record(data_root: str) -> Optional[Dict]:
    try:
        with open(record_path(data_root), encoding="utf-8") as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else None
    except (OSError, ValueError):
        return None


def save_record(data_root: str, rec: Dict) -> None:
    path = record_path(data_root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rec = dict(rec, at=datetime.datetime.now().isoformat(timespec="seconds"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=2)


def test_image() -> Tuple[str, bytes]:
    from src.diagram_model import INPUT_EDGE
    from src.image_utils import make_image, prepare_for_upload

    with open(ASSET, "rb") as f:
        prepared = prepare_for_upload(make_image(f.read(), "selftest"), max_edge=INPUT_EDGE)
    return prepared


def check_server(server, cancelled: Callable[[], bool] = lambda: False) -> Dict:
    """Describe the test diagram with a running llama-server and score the arrows."""
    from src.diagram_model import MAX_TOKENS, image_request_content, parse_model_output, response_text

    media_type, data = test_image()
    t0 = time.perf_counter()
    raw = response_text(server.chat(image_request_content(media_type, data), timeout=SELFTEST_TIMEOUT_S,
                                    max_tokens=MAX_TOKENS, cancelled=cancelled))
    result = score_edges(parse_model_output(raw).connections)
    result["seconds"] = round(time.perf_counter() - t0, 1)
    return result


def runtime_gpu_check(model) -> bool:
    """Called by DiagramModel right after a verified CUDA start. Runs the test only when there is no
    passing GPU record for the current NVIDIA driver; True = keep using the GPU."""
    driver = model._driver_version()
    rec = load_record(model.data_root)
    if rec and rec.get("driver") == driver and (rec.get("cuda") or {}).get("ok"):
        return True
    logging.info(f"Diagram model: running the GPU self-test (NVIDIA driver {driver or 'unknown'}).")
    try:
        result = check_server(model.server)
    except Exception as e:
        result = {"ok": False, "error": repr(e)}
    rec = dict(rec or {}, driver=driver, cuda=result)
    if result.get("ok"):
        rec.update(device="cuda", pinned=False)
        logging.info(f"Diagram model: GPU self-test passed ({result.get('edges_found')}/9 arrows).")
    else:
        rec.update(device="cpu", pinned=True)
        logging.warning(f"Diagram model: GPU self-test FAILED ({result}); the CPU is pinned for this driver.")
    save_record(model.data_root, rec)
    return bool(result.get("ok"))


def run_selftest(models_root: str = "", progress: Callable[[str], None] = lambda m: None,
                 models=None, model_factory=None) -> Dict:
    """Install-time test: each installed build, NVIDIA first. Writes and returns the record."""
    from src.diagram_model import DiagramModel, find_paths
    from src.model_manager import ModelManager

    models = models or ModelManager(root=models_root or None)
    data_root = os.path.dirname(os.path.abspath(models.root))
    paths = find_paths(models)
    if paths is None:
        raise RuntimeError("the diagram-reading component is not installed")
    factory = model_factory or (lambda: DiagramModel(paths, data_root, idle_seconds=0))
    rec: Dict = {"device": "cpu", "pinned": False}
    probe = factory()
    rec["driver"] = probe._driver_version() if paths.cuda_exe else ""

    if paths.cuda_exe:
        progress("Testing the NVIDIA build...")
        server = None
        try:
            server = probe._start_verified_cuda(lambda: False)
            rec["cuda"] = check_server(server) if server is not None else {"ok": False, "error": "GPU not used: " + "; ".join(probe.events)}
        except Exception as e:
            rec["cuda"] = {"ok": False, "error": repr(e)}
        finally:
            if server is not None:
                server.stop()
        progress(f"NVIDIA: {'passed' if rec['cuda'].get('ok') else 'FAILED'} {_summary(rec['cuda'])}")

    progress("Testing the processor (CPU) build...")
    server = None
    try:
        server = probe._start("cpu", lambda: False)
        rec["cpu"] = check_server(server) if server is not None else {"ok": False, "error": "did not start"}
    except Exception as e:
        rec["cpu"] = {"ok": False, "error": repr(e)}
    finally:
        if server is not None:
            server.stop()
    progress(f"CPU: {'passed' if rec['cpu'].get('ok') else 'FAILED'} {_summary(rec['cpu'])}")

    if (rec.get("cuda") or {}).get("ok"):
        rec["device"] = "cuda"
    elif rec.get("cuda") is not None and rec["cpu"].get("ok"):
        rec.update(device="cpu", pinned=True)
    save_record(data_root, rec)
    return rec


def _summary(result: Dict) -> str:
    if "edges_found" in result:
        return f"({result['edges_found']}/{result['edges_true']} arrows, {len(result.get('invented', []))} invented, {result.get('seconds', '?')} s)"
    return f"({result.get('error', '')})"
