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


def download(url: str, dest: str, size: int, sha256: str, attempts: int = 3) -> None:
    if os.path.exists(dest) and os.path.getsize(dest) == size and sha256_file(dest) == sha256:
        print(f"    [OK] already downloaded: {os.path.basename(dest)}")
        return
    last = None
    for attempt in range(1, attempts + 1):
        tmp = dest + ".part"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as out:
                got, next_report, t0 = 0, 0.1, time.time()
                while True:
                    block = resp.read(CHUNK)
                    if not block:
                        break
                    out.write(block)
                    got += len(block)
                    if size > 20_000_000 and got / size >= next_report:
                        rate = got / max(0.001, time.time() - t0) / 1e6
                        print(f"      {os.path.basename(dest)}: {got * 100 // size}% ({rate:.1f} MB/s)", flush=True)
                        next_report += 0.1
            if os.path.getsize(tmp) != size:
                raise IOError(f"size mismatch: got {os.path.getsize(tmp)}, expected {size}")
            digest = sha256_file(tmp)
            if digest != sha256:
                raise IOError(f"sha256 mismatch: got {digest}, expected {sha256}")
            os.replace(tmp, dest)
            print(f"    [OK] {os.path.basename(dest)} ({mb(size)}, sha256 verified)")
            return
        except Exception as e:  # network errors, verification errors
            last = e
            try:
                os.remove(tmp)
            except OSError:
                pass
            print(f"    [!] attempt {attempt}/{attempts} failed for {os.path.basename(dest)}: {e}", flush=True)
            time.sleep(2 * attempt)
    raise RuntimeError(f"could not download {url}: {last}")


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


def cmd_list(args, manifest) -> int:
    mm = ModelManager(root=args.root, manifest=manifest)
    rows = []
    for cname, c in manifest["components"].items():
        down, disk = component_sizes(manifest, cname)
        rows.append({
            "name": cname, "title": c["title"], "description": c.get("description", ""),
            "download_mb": round(down / 1e6), "disk_mb": round(disk / 1e6),
            "packages": c.get("packages", []), "license_note": c.get("license_note", ""),
            "default": bool(c.get("default", False)), "installed": mm.is_component_installed(cname),
            "requires": c.get("requires", []), "notes": c.get("notes", []),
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
                print(f"  [OK] {name} already installed")
                continue
            try:
                install_model(root, name, manifest["models"][name], args.from_dir)
            except Exception as e:
                print(f"  [ERROR] {name}: {e}")
                failed.append(cname)
                break
    shutil.rmtree(os.path.join(root, ".staging"), ignore_errors=True)
    if failed:
        print(f"[ERROR] Failed component(s): {', '.join(failed)}. The app will report them as not installed.")
        return 1
    print("[OK] Model components installed.")
    return 0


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
    p.add_argument("--from-dir", default="", help="reuse matching (sha256-verified) files from this folder")
    args = p.parse_args(argv)
    manifest = load_manifest()
    return {"list": cmd_list, "install": cmd_install, "verify": cmd_verify}[args.command](args, manifest)


if __name__ == "__main__":
    sys.exit(main())
