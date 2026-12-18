"""The headless-Chrome harness the display's browser tests share.

`tests/chrome_harness.py` starts Chrome, drives it over the DevTools protocol
and closes it for every test file that checks the display in a real browser.
What those files rely on is pinned here: the browser named in CHROME_BIN is
the one used, without a browser to run the tests skip instead of failing, a
browser that runs but cannot be driven fails them, and no Chrome process or
profile outlives the tests.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import chrome_harness  # noqa: E402

#: A browser that opens DevTools on a port nobody answers on, then quits.
_UNREACHABLE_BROWSER = """import os, sys, time
profile = [a.split("=", 1)[1] for a in sys.argv if a.startswith("--user-data-dir=")][0]
with open(os.path.join(profile, "DevToolsActivePort"), "w", encoding="utf-8") as f:
    f.write(sys.argv[1] + "\\n/devtools/browser/none\\n")
time.sleep(1)
"""


def _unused_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FindChromeTest(unittest.TestCase):

    def test_chrome_bin_names_the_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = os.path.join(tmp, "my-chrome")
            with open(binary, "wb"):
                pass
            with mock.patch.dict(os.environ, {"CHROME_BIN": binary}):
                self.assertEqual(chrome_harness.find_chrome(), binary)


class StartTest(unittest.TestCase):

    def test_a_browser_that_does_not_start_skips_and_leaves_no_profile(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tempfile, "tempdir", tmp):
            not_a_program = os.path.join(tmp, "chrome.txt")
            with open(not_a_program, "wb"):
                pass
            # Python stands in for a broken install: it rejects Chrome's flags and exits.
            for binary in (sys.executable, not_a_program):
                with self.subTest(binary=binary):
                    with self.assertRaises(unittest.SkipTest):
                        chrome_harness.Chrome(binary)
                    self.assertEqual(os.listdir(tmp), ["chrome.txt"])

    @unittest.skipIf(os.name == "nt", "runs a shell script as the browser")
    def test_a_browser_that_opens_devtools_but_cannot_be_driven_fails(self):
        # Skipping here would leave CI green with no browser test run.
        with tempfile.TemporaryDirectory() as bin_dir, tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(tempfile, "tempdir", tmp):
            script = os.path.join(bin_dir, "browser.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write(_UNREACHABLE_BROWSER)
            browser = os.path.join(bin_dir, "browser")
            with open(browser, "w", encoding="utf-8") as f:
                f.write(f'#!/bin/sh\nexec "{sys.executable}" "{script}" {_unused_port()} "$@"\n')
            os.chmod(browser, 0o755)
            with self.assertRaises(Exception) as raised:
                chrome_harness.Chrome(browser)
            self.assertNotIsInstance(raised.exception, unittest.SkipTest)
            self.assertEqual(os.listdir(tmp), [])


def _running_with(path: str) -> list:
    """Ids of running processes whose command line mentions `path`. Chrome
    passes its profile folder to every helper process it starts."""
    r = subprocess.run(["pgrep", "-f", path], capture_output=True, encoding="utf-8")
    if r.returncode > 1:
        raise RuntimeError(f"pgrep failed: {r.stderr}")
    return r.stdout.split()


@unittest.skipUnless(chrome_harness.CHROME, "needs Chrome or Chromium (set CHROME_BIN)")
@unittest.skipUnless(shutil.which("pgrep"), "lists processes with pgrep")
class CloseTest(unittest.TestCase):
    """Killing Chrome at once left its helpers writing into the profile while
    it was deleted, and CI failed with "Directory not empty"."""

    @staticmethod
    def _still_running(path: str) -> list:
        """Processes that mention `path` once its helpers, which quit on
        their own after the browser, have had a few seconds to do so."""
        deadline = time.monotonic() + 5
        while True:
            pids = _running_with(path)
            if not pids or time.monotonic() > deadline:
                return pids
            time.sleep(0.1)

    def test_closing_leaves_no_chrome_process_and_no_profile(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(tempfile, "tempdir", tmp):
            chrome = chrome_harness.Chrome()
            try:
                page = chrome.new_page()
                self.assertEqual(page.js("1 + 1"), 2)
                self.assertTrue(_running_with(tmp), "pgrep does not see the running Chrome")
            finally:
                chrome.close()
            self.assertEqual(self._still_running(tmp), [])
            self.assertEqual(os.listdir(tmp), [])

    def test_a_chrome_left_open_is_closed_when_the_tests_exit(self):
        # A test class whose setup fails after starting Chrome never reaches
        # its tearDownClass.
        with tempfile.TemporaryDirectory() as tmp:
            code = ("import sys, tempfile, unittest; sys.path.insert(0, sys.argv[1]);"
                    " tempfile.tempdir = sys.argv[2]; import chrome_harness\n"
                    "try:\n    chrome_harness.Chrome().page.js('1')\n"
                    "except unittest.SkipTest as e:\n    print(e)\n    sys.exit(77)\n")
            r = subprocess.run([sys.executable, "-c", code, str(HERE), tmp],
                               capture_output=True, encoding="utf-8", timeout=120)
            if r.returncode == 77:
                self.skipTest(r.stdout.strip())
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self._still_running(tmp), [])
            self.assertEqual(os.listdir(tmp), [])


if __name__ == "__main__":
    unittest.main()
