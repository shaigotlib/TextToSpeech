"""Single-instance guard: a second copy is refused while one runs, and a copy that CRASHED
(killed hard, as in a blue screen or Task Manager "End task") never blocks the next start: the
lock is a named Win32 mutex that Windows releases with the process, not a lock file."""

import os
import subprocess
import sys
import time
import unittest
import uuid

from src import single_instance

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOLDER = (
    "import sys, time; sys.path.insert(0, sys.argv[1]);"
    "from src import single_instance as s;"
    "h = s.acquire(sys.argv[2]);"
    "print('held' if h else 'refused', flush=True);"
    "time.sleep(60)"
)


class TestSingleInstance(unittest.TestCase):
    def setUp(self):
        self.name = f"Local\\ReadAloudTTS_Test_{uuid.uuid4().hex}"

    def start_holder(self):
        p = subprocess.Popen([sys.executable, "-c", HOLDER, ROOT, self.name], stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        self.assertEqual(p.stdout.readline().strip(), "held")
        return p

    def test_second_copy_is_refused_while_the_first_runs(self):
        self.start_holder()
        self.assertIsNone(single_instance.acquire(self.name))

    def test_a_crashed_copy_does_not_block_the_next_start(self):
        p = self.start_holder()
        p.kill()  # TerminateProcess: no cleanup code runs, like a crash
        p.wait(10)
        deadline = time.monotonic() + 5
        handle = None
        while handle is None and time.monotonic() < deadline:
            handle = single_instance.acquire(self.name)
            if handle is None:
                time.sleep(0.1)
        self.assertIsNotNone(handle)
        single_instance.release(handle)

    def test_release_frees_it_in_the_same_process(self):
        h = single_instance.acquire(self.name)
        self.assertIsNotNone(h)
        single_instance.release(h)
        h2 = single_instance.acquire(self.name)
        self.assertIsNotNone(h2)
        single_instance.release(h2)

    def test_no_lock_file_is_used(self):
        import inspect

        src = inspect.getsource(single_instance)
        self.assertNotIn("open(", src)
        self.assertIn("CreateMutexW", src)


if __name__ == "__main__":
    unittest.main()
