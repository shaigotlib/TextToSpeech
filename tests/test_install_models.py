"""Install-time model downloads (fake HTTP, no network): resume after interruption, checksum
and atomic rename, clear offline message, disk-space check, nothing half-installed."""

import hashlib
import io
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from collections import namedtuple
from unittest import mock

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
sys.path.insert(0, TOOLS)
import install_models as im  # noqa: E402

DATA = bytes(range(256)) * 400  # 102,400 bytes
SHA = hashlib.sha256(DATA).hexdigest()


class FakeResp(io.BytesIO):
    def __init__(self, data, status=200, fail_after=None):
        super().__init__(data)
        self.status = status
        self.fail_after = fail_after
        self.sent = 0

    def read(self, n=-1):
        if self.fail_after is not None and self.sent >= self.fail_after:
            raise ConnectionResetError("connection reset by peer")
        chunk = super().read(n if self.fail_after is None else min(n, self.fail_after - self.sent))
        self.sent += len(chunk)
        return chunk

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeServer:
    """Serves DATA; optionally drops the connection after N bytes on the first request."""

    def __init__(self, drop_first_after=None, honor_range=True, offline=False, corrupt=False):
        self.requests = []
        self.drop_first_after = drop_first_after
        self.honor_range = honor_range
        self.offline = offline
        self.data = DATA if not corrupt else DATA[:-1] + b"X"

    def __call__(self, req, timeout=None):
        rng = req.get_header("Range")
        self.requests.append(rng)
        if self.offline:
            raise urllib.error.URLError("getaddrinfo failed")
        start = int(rng.split("=")[1].rstrip("-")) if rng and self.honor_range else 0
        fail = self.drop_first_after if len(self.requests) == 1 else None
        return FakeResp(self.data[start:], status=206 if start else 200, fail_after=fail)


class TestDownload(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tts_dl_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.dest = os.path.join(self.dir, "model.bin")

    def dl(self, server, attempts=3):
        im.download("https://example.invalid/model.bin", self.dest, len(DATA), SHA,
                    attempts=attempts, opener=server, sleep=lambda s: None)

    def test_interrupted_download_resumes_with_range(self):
        server = FakeServer(drop_first_after=40_000)
        self.dl(server)
        self.assertEqual(server.requests, [None, "bytes=40000-"])
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), DATA)
        self.assertFalse(os.path.exists(self.dest + ".part"))

    def test_resume_across_runs_keeps_the_partial_file(self):
        server = FakeServer(drop_first_after=30_000)
        with self.assertRaises(im.OfflineError):
            self.dl(server, attempts=1)  # first run ends offline-ish
        self.assertEqual(os.path.getsize(self.dest + ".part"), 30_000)
        self.assertFalse(os.path.exists(self.dest))  # never a half file under the final name
        server2 = FakeServer()
        self.dl(server2)  # next installer run
        self.assertEqual(server2.requests, ["bytes=30000-"])
        self.assertTrue(os.path.exists(self.dest))

    def test_server_without_range_support_restarts_cleanly(self):
        with open(self.dest + ".part", "wb") as f:
            f.write(DATA[:5000])
        server = FakeServer(honor_range=False)
        self.dl(server)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), DATA)

    def test_checksum_mismatch_discards_and_fails(self):
        server = FakeServer(corrupt=True)
        with self.assertRaises(RuntimeError) as ctx:
            self.dl(server, attempts=2)
        self.assertNotIsInstance(ctx.exception, im.OfflineError)
        self.assertFalse(os.path.exists(self.dest))
        self.assertFalse(os.path.exists(self.dest + ".part"))

    def test_offline_gives_a_clear_message(self):
        with self.assertRaises(im.OfflineError) as ctx:
            self.dl(FakeServer(offline=True), attempts=2)
        msg = str(ctx.exception)
        self.assertIn("example.invalid", msg)
        self.assertIn("run the installer again", msg)


Usage = namedtuple("Usage", "total used free")


class TestDiskSpaceAndAtomicInstall(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tts_models_")
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_low_disk_space_stops_before_downloading(self):
        with self.assertRaises(im.DiskSpaceError) as ctx:
            im.check_disk_space(self.root, 500_000_000, "big-model",
                                disk_usage=lambda p: Usage(10**12, 0, 300_000_000))
        self.assertIn("not enough free disk space", str(ctx.exception))
        im.check_disk_space(self.root, 500_000_000, "big-model",
                            disk_usage=lambda p: Usage(10**12, 0, 2_000_000_000))  # enough

    def test_failed_component_leaves_nothing_installed_and_keeps_staging(self):
        manifest = {
            "components": {"demo": {"title": "Demo", "models": ["demo-model"]}},
            "models": {"demo-model": {"version": "1", "repo": "x/y", "revision": "0" * 40,
                                      "files": [{"path": "model.bin", "size": len(DATA), "sha256": SHA}],
                                      "runtime_files": ["model.bin"]}},
        }
        args = mock.Mock(root=self.root, components="demo", from_dir="", repair=False)
        with mock.patch.object(im, "download", side_effect=im.OfflineError("offline")):
            self.assertEqual(im.cmd_install(args, manifest), 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, "demo-model-1")))
        self.assertTrue(os.path.isdir(os.path.join(self.root, ".staging")))  # resumable next run

        def ok_download(url, dest, size, sha256, **kw):
            with open(dest, "wb") as f:
                f.write(DATA)

        with mock.patch.object(im, "download", side_effect=ok_download):
            self.assertEqual(im.cmd_install(args, manifest), 0)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "demo-model-1", "installed.json")))
        self.assertFalse(os.path.exists(os.path.join(self.root, ".staging")))


if __name__ == "__main__":
    unittest.main()
