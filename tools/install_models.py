"""Install-time model installer for the Read Aloud utility (called by install.ps1).

This is the ONLY code in the project that downloads anything, and it only runs when the user
chose a component in the installer. The running app never imports it.

    python install_models.py list [--root DIR] [--json]
    python install_models.py install --components hebrew-voice,translation [--root DIR]
    python install_models.py verify --components ... [--root DIR]
    (--from-dir DIR: reuse files already downloaded there, only if their sha256 matches)

Every file is fetched from a pinned Hugging Face commit (or, for non-Hugging-Face artifacts such
as the llama.cpp runtime, a pinned release URL) and checked against the sha256 in
src/models_manifest.json before it is used. Zip archives are extracted with path checks. Translation models are then converted locally
to CTranslate2 int8 (tools/marian_to_ct2.py, numpy only). Each model ends up in
<root>/<name>-<version>/ with an installed.json; older versions of the same model are removed.
"""

import argparse
import datetime
import hashlib
import json
import os
import shutil
import sys
import time
import http.client
import socket
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)
sys.path.insert(0, HERE)

from src.model_manager import INSTALLED_MARKER, ModelManager, default_models_root, load_manifest  # noqa: E402

HF_URL = "https://huggingface.co/{repo}/resolve/{revision}/{path}"
USER_AGENT = "ReadAloudTTS-installer/1.0"
CHUNK = 1 << 20


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def mb(n: int) -> str:
    return f"{n / 1e6:.0f} MB"


def component_sizes(manifest: dict, component: str) -> tuple:
    """(download_bytes, disk_bytes) for a component."""
    down = disk = 0
    for name in manifest["components"][component]["models"]:
        m = manifest["models"][name]
        d = sum(f["size"] for f in m["files"])
        down += d
        disk += m.get("disk_bytes", d)
    return down, disk


class OfflineError(RuntimeError):
    """The download source could not be reached (no internet, DNS, proxy, timeouts)."""


class SSLDownloadError(RuntimeError):
    """TLS/SSL certificate verification failed for the download source."""


class DiskSpaceError(RuntimeError):
    pass


NETWORK_ERRORS = (urllib.error.URLError, socket.timeout, ConnectionError, http.client.HTTPException, TimeoutError)
DISK_MARGIN_BYTES = 200_000_000
_CURL_REVOKE_CACHE = {}
_CURL_NETWORK_EXITS = {6, 7, 28, 52, 56}
_CURL_SSL_EXITS = {35, 51, 60, 77, 83}


def _is_ssl_cert_error(exc: BaseException) -> bool:
    """True when exc (or a URLError's reason) is an SSL certificate verification failure."""
    cur = exc
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if isinstance(cur, ssl.SSLError) and "certificate verify failed" in str(cur).lower():
            return True
        if isinstance(cur, urllib.error.URLError):
            cur = cur.reason
            continue
        cur = getattr(cur, "__cause__", None)
    return False


def _system_curl() -> str:
    """Return Windows' built-in Schannel curl.exe path if available."""
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    cand = os.path.join(sys_root, "System32", "curl.exe")
    if os.path.isfile(cand):
        return cand
    return shutil.which("curl.exe") or ""


def _curl_supports_revoke_best_effort(curl: str) -> bool:
    if curl not in _CURL_REVOKE_CACHE:
        try:
            res = subprocess.run(
                [curl, "--help", "tls"], capture_output=True, text=True, timeout=5
            )
            _CURL_REVOKE_CACHE[curl] = "--ssl-revoke-best-effort" in (res.stdout or "")
        except Exception:
            _CURL_REVOKE_CACHE[curl] = False
    return _CURL_REVOKE_CACHE[curl]


def _poll_file_progress(proc: subprocess.Popen, tmp: str, label: str, size: int, have: int) -> None:
    """Poll tmp's size while a child downloader runs, printing the same 10% milestones as urllib."""
    next_report = (have / size if size else 0) + 0.1
    t0 = time.time()
    while proc.poll() is None:
        if size > 20_000_000 and os.path.exists(tmp):
            try:
                got = os.path.getsize(tmp)
            except OSError:
                got = have
            if got / size >= next_report:
                rate = max(0, got - have) / max(0.001, time.time() - t0) / 1e6
                print(f"      {label}: {min(100, got * 100 // size)}% ({rate:.1f} MB/s)", flush=True)
                while got / size >= next_report:
                    next_report += 0.1
        time.sleep(0.25)


def _download_with_curl(curl: str, url: str, tmp: str, size: int, have: int = 0) -> None:
    """Download using Windows curl.exe (Schannel TLS: auto-updates Windows roots & AIA chains)."""
    if have == 0 and os.path.exists(tmp):
        os.remove(tmp)
    cmd = [
        curl,
        "--fail",
        "--location",
        "--silent",
        "--show-error",
        "--user-agent", USER_AGENT,
        "--connect-timeout", "30",
        "--speed-limit", "1024",
        "--speed-time", "60",
    ]
    if _curl_supports_revoke_best_effort(curl):
        cmd.append("--ssl-revoke-best-effort")
    if 0 < have < size:
        cmd += ["--continue-at", "-"]
    cmd += ["--output", tmp, "--", url]
    label = os.path.basename(tmp[:-5] if tmp.endswith(".part") else tmp)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        _poll_file_progress(proc, tmp, label, size, have)
        stderr = (proc.stderr.read() if proc.stderr else "").strip()
    finally:
        if proc.stderr:
            proc.stderr.close()
        proc.wait()
    if proc.returncode != 0:
        if proc.returncode in _CURL_NETWORK_EXITS:
            raise ConnectionError(f"Windows TLS download failed (curl exit {proc.returncode}): {stderr}")
        if proc.returncode in _CURL_SSL_EXITS:
            raise SSLDownloadError(f"Windows TLS certificate check failed (curl exit {proc.returncode}): {stderr}")
        if (proc.returncode == 33 or "416" in stderr) and os.path.exists(tmp):
            os.remove(tmp)
        raise IOError(f"Windows TLS download failed (curl exit {proc.returncode}): {stderr}")


def _download_with_powershell(url: str, tmp: str, size: int, have: int = 0) -> None:
    """Fallback Windows Schannel downloader via .NET HttpWebRequest when curl.exe is absent."""
    if have == 0 and os.path.exists(tmp):
        os.remove(tmp)
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "[System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12; "
        "$req = [System.Net.HttpWebRequest]::Create($env:TTS_DL_URL); "
        "$req.UserAgent = $env:TTS_DL_UA; "
        "$req.Timeout = 60000; "
        "$req.ReadWriteTimeout = 60000; "
        "$have = [int64]$env:TTS_DL_HAVE; "
        "if ($have -gt 0) { $req.AddRange($have) }; "
        "$resp = $req.GetResponse(); "
        "$append = ($have -gt 0 -and [int]$resp.StatusCode -eq 206); "
        "$mode = if ($append) { [System.IO.FileMode]::Append } else { [System.IO.FileMode]::Create }; "
        "$inStream = $resp.GetResponseStream(); "
        "$outStream = [System.IO.File]::Open($env:TTS_DL_TMP, $mode, [System.IO.FileAccess]::Write); "
        "try { $inStream.CopyTo($outStream, 1048576) } finally { $outStream.Close(); $inStream.Close(); $resp.Close() }"
    )
    env = dict(os.environ, TTS_DL_URL=url, TTS_DL_TMP=tmp, TTS_DL_HAVE=str(have), TTS_DL_UA=USER_AGENT)
    label = os.path.basename(tmp[:-5] if tmp.endswith(".part") else tmp)
    proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env,
    )
    try:
        _poll_file_progress(proc, tmp, label, size, have)
        stderr = (proc.stderr.read() if proc.stderr else "").strip()
    finally:
        if proc.stderr:
            proc.stderr.close()
        proc.wait()
    if proc.returncode != 0:
        low = stderr.lower()
        if "ssl" in low or "trust relationship" in low or "certificate" in low:
            raise SSLDownloadError(f"Windows TLS certificate check failed: {stderr}")
        if any(k in low for k in ("remote name", "unable to connect", "timed out", "connection was closed")):
            raise ConnectionError(f"Windows TLS download failed: {stderr}")
        raise IOError(f"Windows TLS download failed: {stderr}")


def download_with_windows_tls(url: str, tmp: str, size: int, have: int = 0) -> None:
    """Download using Windows' native Schannel TLS stack (curl.exe, or .NET HttpWebRequest)."""
    curl = _system_curl()
    if curl:
        _download_with_curl(curl, url, tmp, size, have)
    else:
        _download_with_powershell(url, tmp, size, have)


def _download_with_urllib(url: str, tmp: str, dest: str, size: int, have: int, headers: dict, opener) -> None:
    req = urllib.request.Request(url, headers=headers)
    with opener(req, timeout=60) as resp:
        status = getattr(resp, "status", None) or resp.getcode()
        if have and status != 206:  # server ignored the range: start over
            have = 0
        elif have:
            print(f"      resuming {os.path.basename(dest)} at {mb(have)}", flush=True)
        with open(tmp, "ab" if have else "wb") as out:
            got, next_report, t0 = have, (have / size if size else 0) + 0.1, time.time()
            while True:
                block = resp.read(CHUNK)
                if not block:
                    break
                out.write(block)
                got += len(block)
                if size > 20_000_000 and got / size >= next_report:
                    rate = (got - have) / max(0.001, time.time() - t0) / 1e6
                    print(f"      {os.path.basename(dest)}: {got * 100 // size}% ({rate:.1f} MB/s)", flush=True)
                    next_report += 0.1


def download(url: str, dest: str, size: int, sha256: str, attempts: int = 3,
              opener=urllib.request.urlopen, sleep=time.sleep, windows_downloader=None) -> None:
    """Download to dest + '.part' and rename atomically after the size and sha256 match.
    An interrupted download is RESUMED (HTTP Range) on the next attempt or the next run; the
    partial file is discarded only if the server does not support resuming or the result
    does not verify. On Windows, if Python's OpenSSL cannot verify a newly rolled-over root or
    intermediate certificate, falls back to Windows' native Schannel TLS stack (still verified)."""
    if os.path.exists(dest) and os.path.getsize(dest) == size and sha256_file(dest) == sha256:
        print(f"    [OK] already downloaded: {os.path.basename(dest)}")
        return
    fallback = windows_downloader
    if fallback is None and os.name == "nt" and opener is urllib.request.urlopen:
        fallback = download_with_windows_tls
    tmp = dest + ".part"
    last = None
    network_only = True
    ssl_error = False
    use_windows_tls = False
    for attempt in range(1, attempts + 1):
        have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
        if have > size:
            os.remove(tmp)
            have = 0
        headers = {"User-Agent": USER_AGENT}
        if 0 < have < size:
            headers["Range"] = f"bytes={have}-"
        try:
            if have < size:
                if use_windows_tls and fallback is not None:
                    if have:
                        print(f"      resuming {os.path.basename(dest)} at {mb(have)}", flush=True)
                    fallback(url, tmp, size, have)
                else:
                    need_windows_tls = False
                    try:
                        _download_with_urllib(url, tmp, dest, size, have, headers, opener)
                    except Exception as e:
                        if _is_ssl_cert_error(e):
                            if fallback is not None:
                                need_windows_tls = True
                            else:
                                raise SSLDownloadError(str(e)) from e
                        else:
                            raise
                    if need_windows_tls:
                        use_windows_tls = True
                        host = urllib.parse.urlparse(url).netloc
                        print(f"      [*] Python SSL could not verify {host}; using Windows TLS for {os.path.basename(dest)}...", flush=True)
                        fallback(url, tmp, size, have)
            got = os.path.getsize(tmp)
            if got < size:
                raise ConnectionError(f"connection ended early ({mb(got)} of {mb(size)})")
            if got > size:
                os.remove(tmp)
                raise IOError(f"size mismatch: got {got}, expected {size}")
            digest = sha256_file(tmp)
            if digest != sha256:
                os.remove(tmp)
                raise IOError(f"sha256 mismatch: got {digest}, expected {sha256}")
            os.replace(tmp, dest)
            print(f"    [OK] {os.path.basename(dest)} ({mb(size)}, sha256 verified)")
            return
        except SSLDownloadError as e:
            last = e
            network_only = False
            ssl_error = True
        except urllib.error.HTTPError as e:
            last = e
            network_only = False
            if e.code == 416 and os.path.exists(tmp):  # bad range: discard the partial file
                os.remove(tmp)
        except NETWORK_ERRORS as e:  # keep the partial file: the next attempt/run resumes
            last = e
            if _is_ssl_cert_error(e):
                network_only = False
                ssl_error = True
        except Exception as e:
            last = e
            network_only = False
        print(f"    [!] attempt {attempt}/{attempts} failed for {os.path.basename(dest)}: {last}", flush=True)
        if attempt < attempts:
            sleep(2 * attempt)
    if ssl_error:
        raise SSLDownloadError(
            f"could not verify the TLS certificate for {urllib.parse.urlparse(url).netloc} "
            f"({last}). Check your system clock, corporate proxy/antivirus HTTPS settings, "
            f"or Windows root certificates, then run the installer again."
        )
    if network_only:
        raise OfflineError(
            f"could not reach {urllib.parse.urlparse(url).netloc} "
            f"({last}). Check the internet connection and run the installer again: the download continues where it stopped."
        )
    raise RuntimeError(f"could not download {url}: {last}")


def check_disk_space(root: str, needed: int, what: str, disk_usage=shutil.disk_usage) -> None:
    probe = root
    while probe and not os.path.exists(probe):
        probe = os.path.dirname(probe)
    free = disk_usage(probe or ".").free
    if free < needed + DISK_MARGIN_BYTES:
        raise DiskSpaceError(
            f"not enough free disk space for {what}: needs about {mb(needed + DISK_MARGIN_BYTES)} "
            f"(download + installed size + safety margin), {mb(free)} free on that drive. "
            f"Free up space and run the installer again."
        )


def fetch_file(m: dict, f: dict, dest: str, from_dir: str = "") -> None:
    if from_dir:
        cand = os.path.join(from_dir, os.path.basename(f["path"]))
        if os.path.isfile(cand) and os.path.getsize(cand) == f["size"] and sha256_file(cand) == f["sha256"]:
            if os.path.abspath(cand) != os.path.abspath(dest):
                shutil.copyfile(cand, dest)
            print(f"    [OK] {os.path.basename(dest)} taken from {from_dir} (sha256 verified)")
            return
    url = f.get("url") or HF_URL.format(repo=m["repo"], revision=m["revision"], path=f["path"])
    download(url, dest, f["size"], f["sha256"])


def extract_zip(archive: str, out_dir: str) -> None:
    """Extract every member, refusing absolute paths and '..' (zip-slip)."""
    base = os.path.abspath(out_dir)
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            target = os.path.abspath(os.path.join(base, info.filename))
            if not (target == base or target.startswith(base + os.sep)):
                raise ValueError(f"unsafe path in archive: {info.filename}")
        z.extractall(base)


def install_model(root: str, name: str, m: dict, from_dir: str = "") -> str:
    dir_name = f"{name}-{m['version']}"
    final = os.path.join(root, dir_name)
    staging = os.path.join(root, ".staging", dir_name)
    src_dir = os.path.join(staging, "src")
    os.makedirs(src_dir, exist_ok=True)
    origin = f"{m['repo']} @ {m['revision'][:12]}" if m.get("repo") else m["files"][0].get("url", "")
    print(f"  [*] {name} ({origin})")
    # Free space: what is still to download + the installed size (staging and the final copy
    # coexist until the atomic rename).
    pending = 0
    for f in m["files"]:
        p = os.path.join(src_dir, os.path.basename(f["path"]))
        have = os.path.getsize(p) if os.path.exists(p) else (os.path.getsize(p + ".part") if os.path.exists(p + ".part") else 0)
        pending += max(0, f["size"] - have)
    check_disk_space(root, pending + int(m.get("disk_bytes", sum(f["size"] for f in m["files"]))), name)
    for f in m["files"]:
        fetch_file(m, f, os.path.join(src_dir, os.path.basename(f["path"])), from_dir)

    if m.get("convert") == "marian-to-ct2-int8":
        import marian_to_ct2

        out_dir = os.path.join(staging, "out")
        print("    [*] converting to CTranslate2 int8 (local, no download)...", flush=True)
        marian_to_ct2.convert(src_dir, out_dir, quantization="int8")
    elif m.get("convert") == "unzip":
        out_dir = os.path.join(staging, "out")
        os.makedirs(out_dir, exist_ok=True)
        print("    [*] extracting archive...", flush=True)
        for f in m["files"]:
            extract_zip(os.path.join(src_dir, os.path.basename(f["path"])), out_dir)
    elif m.get("convert"):
        raise ValueError(f"unknown conversion {m['convert']!r}")
    else:
        out_dir = src_dir

    runtime = {}
    for rel in m["runtime_files"]:
        p = os.path.join(out_dir, rel)
        if not os.path.isfile(p):
            raise RuntimeError(f"{name}: runtime file missing after install: {rel}")
        runtime[rel] = {"size": os.path.getsize(p), "sha256": sha256_file(p)}
    # Keep only the runtime files (sources such as model.safetensors are not needed later),
    # unless the model keeps its whole extracted archive (e.g. a runtime with many DLLs).
    for entry in os.listdir(out_dir):
        if entry not in runtime and not m.get("keep_all_files"):
            p = os.path.join(out_dir, entry)
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
    meta = {
        "name": name,
        "version": m["version"],
        "repo": m.get("repo", ""),
        "revision": m.get("revision", ""),
        "license": m.get("license", ""),
        "sources": {f["path"]: {"size": f["size"], "sha256": f["sha256"], "url": f.get("url", "")} for f in m["files"]},
        "conversion": m.get("convert"),
        "files": runtime,
        "installed_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    with open(os.path.join(out_dir, INSTALLED_MARKER), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    if os.path.exists(final):
        shutil.rmtree(final)
    os.replace(out_dir, final)
    shutil.rmtree(staging, ignore_errors=True)
    # Remove older versions of the same model.
    for entry in os.listdir(root):
        if entry.startswith(name + "-") and entry != dir_name and os.path.isdir(os.path.join(root, entry)):
            shutil.rmtree(os.path.join(root, entry), ignore_errors=True)
            print(f"    [*] removed old version {entry}")
    size = sum(os.path.getsize(os.path.join(dp, fn)) for dp, _, fns in os.walk(final) for fn in fns)
    print(f"    [OK] installed {dir_name} ({mb(size)})")
    return final


def component_eligibility(c: dict, nvidia_query=None) -> tuple:
    """(eligible, note) for components with a hardware condition ("nvidia-cuda")."""
    if c.get("condition") != "nvidia-cuda":
        return True, ""
    from src.gpu import cuda_eligibility, query_nvidia

    return cuda_eligibility((nvidia_query or query_nvidia)())


def cmd_list(args, manifest, nvidia_query=None) -> int:
    mm = ModelManager(root=args.root, manifest=manifest)
    rows = []
    for cname, c in manifest["components"].items():
        down, disk = component_sizes(manifest, cname)
        if not c.get("models"):
            down = disk = c.get("pip_download_mb", 0) * 1_000_000
        eligible, eligibility_note = component_eligibility(c, nvidia_query)
        rows.append({
            "name": cname, "title": c["title"], "description": c.get("description", ""),
            "download_mb": round(down / 1e6), "disk_mb": round(disk / 1e6),
            "packages": c.get("packages", []), "license_note": c.get("license_note", ""),
            "default": bool(c.get("default", False)), "installed": mm.is_component_installed(cname),
            "requires": c.get("requires", []), "notes": c.get("notes", []),
            "image_engine": c.get("image_engine", ""), "ram_mb": c.get("ram_mb", 0), "speed_note": c.get("speed_note", ""),
            "question": c.get("question", ""), "eligible": eligible, "eligibility_note": eligibility_note,
            "data_paths": c.get("data_paths", []),
            "model_dirs": [f"{m}-{manifest['models'][m]['version']}" for m in c["models"]],
        })
    if args.json:
        print(json.dumps(rows))
    else:
        for r in rows:
            state = "installed" if r["installed"] else "not installed"
            print(f"{r['name']}: {r['title']} - download {r['download_mb']} MB, disk {r['disk_mb']} MB ({state})")
    return 0


def parse_components(value: str, manifest: dict) -> list:
    names = [c.strip() for c in (value or "").split(",") if c.strip() and c.strip().lower() != "none"]
    unknown = [c for c in names if c not in manifest["components"]]
    if unknown:
        raise SystemExit(f"unknown component(s): {', '.join(unknown)}")
    return names


def cmd_install(args, manifest) -> int:
    root = args.root
    os.makedirs(root, exist_ok=True)
    mm = ModelManager(root=root, manifest=manifest)
    failed = []
    for cname in parse_components(args.components, manifest):
        print(f"[*] Component '{cname}': {manifest['components'][cname]['title']}")
        for name in manifest["components"][cname]["models"]:
            if mm.model_dir(name) is not None:
                if not getattr(args, "repair", False) or verify_model(root, name, manifest["models"][name]):
                    print(f"  [OK] {name} already installed")
                    continue
                print(f"  [!] {name}: files do not match installed.json; reinstalling (repair)")
                shutil.rmtree(os.path.join(root, f"{name}-{manifest['models'][name]['version']}"), ignore_errors=True)
            try:
                install_model(root, name, manifest["models"][name], args.from_dir)
            except OfflineError as e:
                print(f"  [ERROR] {name}: no internet connection: {e}")
                failed.append(cname)
                break
            except SSLDownloadError as e:
                print(f"  [ERROR] {name}: TLS/SSL certificate error: {e}")
                failed.append(cname)
                break
            except DiskSpaceError as e:
                print(f"  [ERROR] {name}: {e}")
                failed.append(cname)
                break
            except Exception as e:
                print(f"  [ERROR] {name}: {e}")
                failed.append(cname)
                break
    for cname in parse_components(args.components, manifest):
        hook = manifest["components"][cname].get("post_install")
        if cname in failed or not hook:
            continue
        if hook == "diagram-selftest":
            run_diagram_selftest(root)
    if failed:
        # Keep .staging: verified files and partial downloads are reused by the next run.
        print(f"[ERROR] Failed component(s): {', '.join(failed)}. Nothing half-installed was left in place; "
              f"the app reports them as not installed. Run the installer again to finish (downloads resume).")
        return 1
    shutil.rmtree(os.path.join(root, ".staging"), ignore_errors=True)
    print("[OK] Model components installed.")
    return 0


def verify_model(root: str, name: str, m: dict) -> bool:
    path = os.path.join(root, f"{name}-{m['version']}")
    try:
        with open(os.path.join(path, INSTALLED_MARKER), encoding="utf-8") as f:
            meta = json.load(f)
        return all(sha256_file(os.path.join(path, rel)) == info["sha256"] for rel, info in meta["files"].items())
    except Exception:
        return False


def run_diagram_selftest(root: str) -> None:
    """Describe the bundled test diagram with each installed build (CPU, and CUDA if installed)
    and record which one to use (see src/diagram_selftest.py). Never fails the install."""
    print("[*] Diagram reading self-test (describes a test diagram on this computer; up to a minute on the processor)...", flush=True)
    try:
        from src.diagram_selftest import run_selftest

        result = run_selftest(models_root=root, progress=lambda msg: print(f"    {msg}", flush=True))
        where = "NVIDIA graphics card" if result.get("device") == "cuda" else "processor (CPU)"
        print(f"[OK] Self-test done: diagrams will be described on the {where}.", flush=True)
    except Exception as e:
        print(f"[!] The diagram self-test could not run ({e}). The app runs it again on first use.", flush=True)


def cmd_verify(args, manifest) -> int:
    root = args.root
    ok = True
    for cname in parse_components(args.components, manifest):
        for name in manifest["components"][cname]["models"]:
            m = manifest["models"][name]
            path = os.path.join(root, f"{name}-{m['version']}")
            try:
                with open(os.path.join(path, INSTALLED_MARKER), encoding="utf-8") as f:
                    meta = json.load(f)
                for rel, info in meta["files"].items():
                    if sha256_file(os.path.join(path, rel)) != info["sha256"]:
                        raise IOError(f"checksum mismatch: {rel}")
                print(f"[OK] {name}: all files match installed.json")
            except Exception as e:
                ok = False
                print(f"[ERROR] {name}: {e}")
    return 0 if ok else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=["list", "install", "verify"])
    p.add_argument("--root", default=default_models_root())
    p.add_argument("--components", default="")
    p.add_argument("--json", action="store_true")
    # Also settable as TEXTTOSPEECH_MODELS_FROM (so install.ps1 can reuse files downloaded earlier,
    # for example by a previous install or a test run). Files are used ONLY if size and sha256 match.
    p.add_argument("--from-dir", default=os.environ.get("TEXTTOSPEECH_MODELS_FROM", ""),
                   help="reuse matching (sha256-verified) files from this folder (env: TEXTTOSPEECH_MODELS_FROM)")
    p.add_argument("--repair", action="store_true", help="re-check installed files (sha256) and reinstall broken ones")
    args = p.parse_args(argv)
    manifest = load_manifest()
    return {"list": cmd_list, "install": cmd_install, "verify": cmd_verify}[args.command](args, manifest)


if __name__ == "__main__":
    sys.exit(main())
