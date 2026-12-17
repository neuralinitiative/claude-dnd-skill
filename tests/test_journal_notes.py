"""Each player's notes reach their phone, and nothing hidden goes with them.

WHY
===
A player keeps notes about the campaign (names, promises, clues), and the DM
writes in them when the player asks. The phone opened as a character shows
that character's notes on a Notes tab. The campaign folder also holds the
DM's hidden prep (`state.md`, `npcs.md`, `world.md`, `dm/`), so the display
serves only fixed files from the campaign's `journal/` folder:
`journal/<character>-notes.md`, found by the name as given, then its slug,
the way the Sheet tab finds `characters/<name>.md`.

A visible file can still hold a hidden part inside Obsidian comments
(`%% … %%`). The server strips them before the file leaves the machine, so
nothing hidden ever reaches a phone; an unclosed `%%` hides the rest of the
file (it fails closed), and `%%` inside code stays as written.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import quote

ROOT = pathlib.Path(__file__).resolve().parent.parent
DISPLAY = ROOT / "skills" / "dnd" / "display"
SCRIPTS = ROOT / "skills" / "dnd" / "scripts"


def _load_app(tmp: str):
    """Import the display app with its runtime state in `tmp`."""
    saved_env = {k: os.environ.get(k) for k in ("DND_RUNTIME_DIR", "DND_CAMPAIGN_ROOT")}
    saved_rt = sys.modules.pop("runtime_paths", None)
    os.environ["DND_CAMPAIGN_ROOT"] = tmp
    os.environ["DND_RUNTIME_DIR"] = os.path.join(tmp, ".runtime")
    sys.path.insert(0, str(DISPLAY))
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location("dndapp_journal", DISPLAY / "dnd-display-app.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    except Exception as exc:                          # flask/deps absent
        raise unittest.SkipTest(f"display app not importable: {exc}")
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # Never leave this temp-dir runtime_paths behind for the next import.
        sys.modules.pop("runtime_paths", None)
        if saved_rt is not None:
            sys.modules["runtime_paths"] = saved_rt


class _JournalCase(unittest.TestCase):
    CAMPAIGN = "demo"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        try:
            cls.m = _load_app(cls.tmp)
        except unittest.SkipTest:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise
        cls.client = cls.m.app.test_client()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # A fresh data root per test, holding one campaign with a journal.
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        env = mock.patch.dict(os.environ, {
            "DND_CAMPAIGN_ROOT": str(self.root),
            "HOME": str(self.root / "home"),
            "USERPROFILE": str(self.root / "home"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.camp = self.root / "campaigns" / self.CAMPAIGN
        self.journal = self.camp / "journal"
        self.journal.mkdir(parents=True)
        pathlib.Path(self.m.CAMP_FILE).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(self.m.CAMP_FILE).write_text(self.CAMPAIGN, encoding="utf-8")

    def notes(self, name: str, headers=None):
        return self.client.get("/journal/notes/" + quote(name), headers=headers or {})

    def text(self, name: str) -> str:
        r = self.notes(name)
        self.assertEqual(r.status_code, 200, r.data)
        return r.get_data(as_text=True)


class NotesRouteTests(_JournalCase):
    def test_a_characters_notes_are_served_from_the_journal_by_slug(self):
        (self.journal / "ann-lee-notes.md").write_text("# Ann's notes\nThe miller owes us.\n", encoding="utf-8")
        r = self.notes("Ann Lee")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn("The miller owes us.", r.get_data(as_text=True))
        self.assertEqual(r.headers.get("Content-Type"), "text/markdown; charset=utf-8")
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")

    def test_notes_saved_with_windows_line_endings_reach_the_phone_with_newlines(self):
        # Notepad saves "\r\n" (and an old Mac editor a lone "\r"): the phone
        # gets the same text as from any other editor.
        for eol in (b"\r\n", b"\r"):
            with self.subTest(eol=eol):
                (self.journal / "ann-lee-notes.md").write_bytes(
                    b"# Ann's notes" + eol + b"The miller owes us." + eol)
                self.assertEqual(self.text("Ann Lee"), "# Ann's notes\nThe miller owes us.\n")

    def test_a_utf8_byte_order_mark_is_not_served(self):
        # Some editors start a UTF-8 file with one; on the phone it would keep
        # the first line from showing as a heading.
        (self.journal / "ann-lee-notes.md").write_bytes(b"\xef\xbb\xbf# Ann's notes\n")
        self.assertEqual(self.text("Ann Lee"), "# Ann's notes\n")

    def test_a_stray_byte_that_is_not_utf8_does_not_break_the_tab(self):
        (self.journal / "ann-lee-notes.md").write_bytes(b"# Notes\nPaid 2 sp \xa0to the ferryman.\n")
        self.assertIn("to the ferryman.", self.text("Ann Lee"))

    def test_no_notes_file_and_no_campaign_are_404(self):
        self.assertEqual(self.notes("Ann Lee").status_code, 404)
        pathlib.Path(self.m.CAMP_FILE).write_text("", encoding="utf-8")
        (self.journal / "ann-lee-notes.md").write_text("x\n", encoding="utf-8")
        self.assertEqual(self.notes("Ann Lee").status_code, 404)

    def test_notes_are_found_the_way_the_sheet_is(self):
        # The name as given, then its hyphen slug, then the slug npc_rename.py
        # gives a PC (ann_lee): the same lookup as /character/<name>.
        for fname, name in (("Bo Reed-notes.md", "Bo Reed"), ("mira_vale-notes.md", "Mira Vale")):
            with self.subTest(fname=fname):
                (self.journal / fname).write_text(f"# {name}\nseen\n", encoding="utf-8")
                self.assertIn(f"# {name}", self.text(name))

    def test_names_in_any_script_find_their_notes(self):
        _need_unicode_file_names(self)
        for fname, name in (("李明-notes.md", "李明"), ("зоя-петрова-notes.md", "Зоя Петрова"),
                            # Vowel signs are combining marks: dropping them made
                            # Kiran (किरण) ask for Karan (करण).
                            ("किरण-notes.md", "किरण"), ("สมศักดิ์-notes.md", "สมศักดิ์")):
            with self.subTest(name=name):
                (self.journal / fname).write_text(f"# {name}\n", encoding="utf-8", newline="\n")
                self.assertEqual(self.text(name), f"# {name}\n")


    def test_each_mark_keeping_form_of_a_name_is_found(self):
        _need_unicode_file_names(self)
        for fname in ("किरण दास-notes.md", "किरण-दास-notes.md", "किरण_दास-notes.md"):
            with self.subTest(fname=fname):
                (self.journal / fname).write_text(f"# {fname}\n", encoding="utf-8", newline="\n")
                self.assertEqual(self.text("किरण दास"), f"# {fname}\n")
                (self.journal / fname).unlink()

    def test_a_letter_outside_ascii_is_not_dropped(self):
        # Dropping the ë once made "Zoë Hart" ask for "Zo Hart": another
        # character's notes.
        _need_unicode_file_names(self)
        (self.journal / "Zo Hart-notes.md").write_text("# Zo's notes\n", encoding="utf-8", newline="\n")
        (self.journal / "zoë-hart-notes.md").write_text("# Zoë's notes\n", encoding="utf-8", newline="\n")
        self.assertEqual(self.text("Zoë Hart"), "# Zoë's notes\n")

    def test_another_web_page_cannot_read_notes(self):
        # In localhost mode there is no token: only the browser's same-origin
        # rule keeps a page from another site out, so the journal sends no
        # CORS header. The phone's own page is same-origin and needs none.
        (self.journal / "ann-lee-notes.md").write_text("The miller owes us.\n", encoding="utf-8")
        r = self.notes("Ann Lee", {"Origin": "http://elsewhere.example"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Access-Control-Allow-Origin", r.headers)
        pre = self.client.options("/journal/notes/Ann%20Lee", headers={
            "Origin": "http://elsewhere.example", "Access-Control-Request-Method": "GET"})
        self.assertNotIn("Access-Control-Allow-Origin", pre.headers)
        # The other routes keep the CORS they had.
        other = self.client.get("/ping", headers={"Origin": "http://elsewhere.example"})
        self.assertIn("Access-Control-Allow-Origin", other.headers)


def _need_unicode_file_names(test: unittest.TestCase) -> None:
    try:
        os.fsencode("李明 Зоя ë किरण สมศักดิ์ İ")
    except UnicodeEncodeError:
        # An ASCII locale cannot name such a file at all; the UTF-8 and
        # Windows jobs cover it.
        test.skipTest("this locale cannot name a file outside ASCII")


class SheetNameTests(_JournalCase):
    """The Sheet tab shares the lookup, so it finds the same names."""

    def sheet(self, name: str) -> str:
        r = self.client.get("/character/" + quote(name))
        self.assertEqual(r.status_code, 200, r.data)
        return r.get_data(as_text=True)

    def test_names_in_any_script_find_their_sheet(self):
        _need_unicode_file_names(self)
        chars = self.camp / "characters"
        chars.mkdir()
        for fname, name in (("李明.md", "李明"), ("зоя-петрова.md", "Зоя Петрова"),
                            ("किरण.md", "किरण"), ("สมศักดิ์.md", "สมศักดิ์")):
            with self.subTest(name=name):
                (chars / fname).write_text(f"# {name}\n", encoding="utf-8")
                self.assertEqual(self.sheet(name), f"# {name}\n")

    def test_a_letter_outside_ascii_is_not_dropped(self):
        _need_unicode_file_names(self)
        chars = self.camp / "characters"
        chars.mkdir()
        (chars / "Zo Hart.md").write_text("# Zo Hart\n", encoding="utf-8")
        (chars / "zoë-hart.md").write_text("# Zoë Hart\n", encoding="utf-8")
        self.assertEqual(self.sheet("Zoë Hart"), "# Zoë Hart\n")


class NameFormTests(unittest.TestCase):
    """The file lookup keeps marks with its own slugs; slug(), which keys the
    name registry and names the sheets npc_rename.py renames, stays as it was."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(SCRIPTS))
        try:
            import name_registry
        finally:
            sys.path.remove(str(SCRIPTS))
        cls.nr = name_registry

    def test_the_registry_slug_is_unchanged(self):
        slug = self.nr.slug
        self.assertEqual(slug("किरण"), "करण")                 # marks dropped, as before
        self.assertEqual(slug("Zoë Hart"), "zoë_hart")
        self.assertEqual(slug("Zoe\u0308"), "zoe")           # decomposed ë

    def test_without_marks_the_lookup_slug_is_the_registry_slug(self):
        # So every sheet npc_rename.py saved under slug() is still found.
        for name in ("Ann Lee", "Mira Vale-Stone", "Zoë Hart", "İpek", "Ann Lee (A.L.)", "ΑΝΝΑ ΣΟΦΙΑΣ"):
            with self.subTest(name=name):
                self.assertEqual(self.nr._snake_slug(name), self.nr.slug(name))

    def test_no_form_drops_a_mark(self):
        self.assertNotIn("करण", self.nr.file_stems("किरण"))
        self.assertEqual(self.nr.file_stems("Zoe\u0308 Hart"), self.nr.file_stems("Zoë Hart"))

    def test_a_greek_final_sigma_stays_final(self):
        self.assertEqual(self.nr.hyphen_slug("ΑΝΝΑ ΣΟΦΙΑΣ"), "αννα-σοφιας")


class OnlyTheNotesFileTests(_JournalCase):
    """Nothing outside journal/<character>-notes.md is ever served."""

    SECRET = "SECRET-PREP"

    def setUp(self):
        super().setUp()
        for rel in ("state.md", "npcs.md", "world.md", "secrets.md", "ann-lee-notes.md",
                    "dm/ann-lee-notes.md", "dm/notes.md", "characters/ann-lee-notes.md",
                    "journal/draft.md", "journal/events.md"):
            path = self.camp / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {self.SECRET} {rel}\n", encoding="utf-8")
        (self.journal / "bo-notes.md").write_text("# Bo's notes\n", encoding="utf-8")

    def assert_nothing_hidden_for(self, raw_paths):
        # The control: the route itself works, so a refusal below is a refusal.
        self.assertIn("Bo's notes", self.text("Bo"))
        for raw in raw_paths:
            with self.subTest(path=raw):
                r = self.client.get(raw)
                self.assertNotEqual(r.status_code, 200)
                self.assertNotIn(self.SECRET, r.get_data(as_text=True))

    def test_other_campaign_files_are_never_served(self):
        self.assert_nothing_hidden_for(
            "/journal/notes/" + quote(n, safe="")
            for n in ("state", "npcs", "world", "secrets", "dm", "draft", "events",
                      "characters", "journal"))

    def test_a_notes_file_outside_journal_is_not_served(self):
        # ann-lee-notes.md exists in the campaign folder, dm/ and characters/,
        # but not in journal/.
        self.assert_nothing_hidden_for(["/journal/notes/Ann%20Lee"])

    def test_paths_cannot_leave_the_journal(self):
        self.assert_nothing_hidden_for([
            "/journal/notes/../state",
            "/journal/notes/..%2Fstate",
            "/journal/notes/%2e%2e%2fstate",
            "/journal/notes/%2e%2e",
            "/journal/notes/..%5Cstate",
            "/journal/notes/%252e%252e%252fstate",
            "/journal/notes/" + quote(str(self.camp / "state"), safe=""),
            "/journal/notes//" + str(self.camp / "state").lstrip("/"),
            "/journal/notes/dm%2Fann-lee",
            "/journal/" + quote("../state.md", safe=""),
            "/journal/state.md",
            "/journal/draft.md",
            "/journal/events.md",
        ])

    def _symlink(self, link: pathlib.Path, target: pathlib.Path, is_dir=False):
        try:
            os.symlink(target, link, target_is_directory=is_dir)
        except (OSError, NotImplementedError) as e:   # Windows without the privilege
            self.skipTest(f"cannot create a symlink here: {e}")

    def test_a_symlinked_notes_file_is_not_followed(self):
        self._symlink(self.journal / "ann-lee-notes.md", self.camp / "state.md")
        self.assert_nothing_hidden_for(["/journal/notes/Ann%20Lee"])

    def test_a_symlinked_journal_folder_is_not_followed(self):
        shutil.rmtree(self.journal)
        self._symlink(self.journal, self.camp / "dm", is_dir=True)
        r = self.notes("Ann Lee")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(self.SECRET, r.get_data(as_text=True))
        # The control: the same file in a real journal/ folder is served.
        os.unlink(self.journal)
        self.journal.mkdir()
        (self.journal / "ann-lee-notes.md").write_text("# Ann's notes\n", encoding="utf-8")
        self.assertIn("Ann's notes", self.text("Ann Lee"))

    def test_a_journal_folder_swapped_for_a_link_mid_request_is_not_followed(self):
        # journal/ is a real folder when the request starts and becomes a link
        # to dm/ just before the reader opens it.
        if not self.m._JOURNAL_DIR_FD:
            self.skipTest("this reader resolves paths instead of opening the folder")
        real_open = os.open
        journal = os.path.realpath(self.journal)
        swapped = []

        def swap_then_open(path, *args, **kwargs):
            path = os.fspath(path)
            if not swapped and os.path.isabs(path) and os.path.realpath(path) == journal:
                swapped.append(path)                 # once: rmtree opens paths too
                shutil.rmtree(self.journal)
                os.symlink(self.camp / "dm", self.journal, target_is_directory=True)
            return real_open(path, *args, **kwargs)

        with mock.patch("os.open", swap_then_open):
            r = self.notes("Ann Lee")
        self.assertTrue(os.path.islink(self.journal))     # the swap happened
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(self.SECRET, r.get_data(as_text=True))

    def test_a_read_error_is_an_error_not_the_next_file(self):
        # Two forms exist; the first can't be read. Serving the second, or
        # answering "no notes", would hide the problem: say so, as /character does.
        (self.journal / "Ann Lee-notes.md").write_text("# The first\n", encoding="utf-8")
        (self.journal / "ann-lee-notes.md").write_text("# The second\n", encoding="utf-8")
        real_fstat = os.fstat
        calls = []

        def fail_once(fd):
            calls.append(fd)
            if len(calls) == 1:
                raise OSError(5, "Input/output error")
            return real_fstat(fd)

        with mock.patch("os.fstat", fail_once):
            r = self.notes("Ann Lee")
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.get_data(as_text=True), "Read error")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes here")
    def test_a_named_pipe_never_holds_up_the_request(self):
        os.mkfifo(self.journal / "ann-lee-notes.md")
        done = []
        worker = threading.Thread(target=lambda: done.append(self.notes("Ann Lee").status_code),
                                  daemon=True)
        worker.start()
        worker.join(10)
        if not done:      # unblock the reader so the thread can end
            fd = os.open(self.journal / "ann-lee-notes.md", os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
        self.assertEqual(done, [404])

    @unittest.skipUnless(sys.platform == "win32", "a junction is a Windows link")
    def test_a_journal_folder_that_is_a_junction_is_not_followed(self):
        import _winapi
        shutil.rmtree(self.journal)
        _winapi.CreateJunction(str(self.camp / "dm"), str(self.journal))
        r = self.notes("Ann Lee")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(self.SECRET, r.get_data(as_text=True))


class PortableReaderTests(OnlyTheNotesFileTests):
    """The same checks through the reader used where the OS can't open a
    file inside an open folder (Windows): realpath, lstat and fstat."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(self.m, "_JOURNAL_DIR_FD", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_file_replaced_after_its_check_is_refused(self):
        # The file checked (lstat) must be the file opened (fstat): stand in
        # for a swap by letting the open land on another file.
        (self.journal / "ann-lee-notes.md").write_text("# Ann's notes\n", encoding="utf-8")
        real_open = open
        notes = os.path.realpath(self.journal / "ann-lee-notes.md")
        decoy = str(self.camp / "dm" / "ann-lee-notes.md")

        def open_elsewhere(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.path.realpath(path) == notes:
                path = decoy
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", open_elsewhere):
            r = self.notes("Ann Lee")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(self.SECRET, r.get_data(as_text=True))


class HiddenPartTests(_JournalCase):
    """`%% … %%` is stripped on the server, before the file leaves the machine."""

    def served(self, body: str) -> str:
        (self.journal / "ann-lee-notes.md").write_text(body, encoding="utf-8")
        return self.text("Ann Lee")

    def test_an_inline_comment_is_stripped(self):
        out = self.served("The smith sells rope for 1 gp %%but owes the guild%%, cheap.\n")
        self.assertNotIn("guild", out)
        self.assertNotIn("%%", out)
        self.assertIn("The smith sells rope for 1 gp", out)
        self.assertIn(", cheap.", out)

    def test_a_comment_across_lines_is_stripped(self):
        out = self.served("# Notes\nMet the ferryman.\n%%\nHe is the smuggler.\nAmbush at the ford.\n%%\nPaid 2 sp.\n")
        for hidden in ("smuggler", "Ambush", "%%"):
            self.assertNotIn(hidden, out)
        self.assertIn("Met the ferryman.", out)
        self.assertIn("Paid 2 sp.", out)

    def test_a_comment_across_windows_lines_is_stripped(self):
        (self.journal / "ann-lee-notes.md").write_bytes(
            b"Met the ferryman.\r\n%%\r\nHe is the smuggler.\r\n%%\r\nPaid 2 sp. %%Ambush\r\nat the ford.%%\r\n")
        self.assertEqual(self.text("Ann Lee"), "Met the ferryman.\n\nPaid 2 sp. \n")

    SAVED = "Met the ferryman. %%The secret: he is the smuggler.%%\r\nPaid 2 sp.\r\n"

    def test_notes_saved_as_utf16_or_utf32_are_decoded_by_their_bom(self):
        # Notepad's "Unicode" is UTF-16 with a byte order mark. Read as UTF-8,
        # its "%%" was "%\0%\0": nothing was hidden, and the secret reached
        # the phone between NULs.
        for codec in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            with self.subTest(codec=codec):
                (self.journal / "ann-lee-notes.md").write_bytes(("﻿" + self.SAVED).encode(codec))
                self.assertEqual(self.text("Ann Lee"), "Met the ferryman. \nPaid 2 sp.\n")

    def test_utf16_without_a_bom_is_refused_never_served(self):
        # Without a mark there's no telling how to read it, and read as UTF-8
        # nothing in it is hidden: fail closed.
        (self.journal / "ann-lee-notes.md").write_bytes(self.SAVED.encode("utf-16-le"))
        r = self.notes("Ann Lee")
        self.assertEqual((r.status_code, r.get_data(as_text=True)), (500, "Unsupported encoding"))
        self.assertNotIn("secret", r.get_data(as_text=True).replace("\0", ""))

    def test_an_unclosed_comment_hides_the_rest_of_the_file(self):
        out = self.served("Met the ferryman. %%He is the smuggler.\n\nAmbush at the ford.\n")
        self.assertIn("Met the ferryman.", out)
        for hidden in ("smuggler", "Ambush", "%%"):
            self.assertNotIn(hidden, out)

    def test_code_never_shields_a_hidden_part(self):
        # Every %% starts or ends a hidden part, code or not: the server
        # parses no markdown, so it can't misjudge what is code.
        for line in ("<div>`a %%` Secret door `%% b</div>",
                     "[`%%`](x) Secret door [`%%`](y)",
                     "`%%%` Secret door %% me`",
                     "<div>`%%` Secret door, and the rest of the file",
                     "```\n%% Secret door %%\n```",
                     "Use \\` to quote. %% Secret door. %% and ` ends.",
                     '<a title="`"> %% Secret door. %% `x`',
                     "| `a | %% Secret door. %% | b` |",
                     "```\nstray fence\n%% Secret door. %%"):
            with self.subTest(line=line):
                out = self.served("Visible.\n" + line + "\n")
                self.assertNotIn("Secret door", out)
                self.assertIn("Visible.", out)


class RenameTests(_JournalCase):
    """`npc_rename.py --type pc` moves the player's notes with the sheet."""

    def setUp(self):
        super().setUp()
        # Fixtures are written with "\n" on every OS (text mode would write
        # "\r\n" on Windows), so the text compared below is the same there.
        (self.camp / "state.md").write_text("# State\nParty: Mira Vale\n", encoding="utf-8", newline="\n")
        (self.camp / "characters").mkdir()
        (self.camp / "characters" / "mira_vale.md").write_text("# Mira Vale\n", encoding="utf-8", newline="\n")
        # Named as the DM is told to: the hyphen slug.
        (self.journal / "mira-vale-notes.md").write_text("# Mira Vale — notes\nThe miller owes us.\n",
                                                         encoding="utf-8", newline="\n")

    def rename(self, *extra, new="Ann Lee"):
        out = subprocess.run(
            [sys.executable, str(SCRIPTS / "npc_rename.py"), "--campaign", self.CAMPAIGN,
             "--old", "Mira Vale", "--new", new, "--type", "pc", *extra],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return out.stdout

    def test_a_renamed_pc_keeps_their_notes(self):
        self.rename("--yes")
        self.assertEqual(self.text("Ann Lee"), "# Ann Lee — notes\nThe miller owes us.\n")
        # The documented hyphen form, as the file had.
        self.assertEqual(sorted(p.name for p in self.journal.iterdir()), ["ann-lee-notes.md"])

    def test_the_dry_run_lists_the_move_and_moves_nothing(self):
        out = self.rename("--dry-run")
        self.assertIn("journal/mira-vale-notes.md → journal/ann-lee-notes.md", out)
        self.assertEqual(sorted(p.name for p in self.journal.iterdir()), ["mira-vale-notes.md"])
        self.assertIn("# Mira Vale", (self.journal / "mira-vale-notes.md").read_text(encoding="utf-8"))

    def _symlink(self, link: pathlib.Path, target: pathlib.Path, is_dir=False):
        try:
            os.symlink(target, link, target_is_directory=is_dir)
        except (OSError, NotImplementedError) as e:   # Windows without the privilege
            self.skipTest(f"cannot create a symlink here: {e}")

    def test_a_symlinked_journal_folder_is_left_alone(self):
        # The display never reads through a link in journal/; nor does the rename.
        dm = self.camp / "dm"
        dm.mkdir()
        shutil.move(str(self.journal / "mira-vale-notes.md"), str(dm / "mira-vale-notes.md"))
        shutil.rmtree(self.journal)
        self._symlink(self.journal, dm, is_dir=True)
        self.rename("--yes")
        self.assertEqual(sorted(p.name for p in dm.iterdir()), ["mira-vale-notes.md"])
        self.assertIn("# Mira Vale", (dm / "mira-vale-notes.md").read_text(encoding="utf-8"))

    @unittest.skipUnless(sys.platform == "win32", "a junction is a Windows link")
    def test_a_journal_folder_that_is_a_junction_is_left_alone(self):
        import _winapi
        dm = self.camp / "dm"
        dm.mkdir()
        shutil.move(str(self.journal / "mira-vale-notes.md"), str(dm / "mira-vale-notes.md"))
        shutil.rmtree(self.journal)
        _winapi.CreateJunction(str(dm), str(self.journal))
        self.rename("--yes")
        self.assertEqual(sorted(p.name for p in dm.iterdir()), ["mira-vale-notes.md"])
        self.assertIn("# Mira Vale", (dm / "mira-vale-notes.md").read_text(encoding="utf-8"))

    def test_a_symlinked_notes_file_is_left_alone(self):
        target = self.camp / "elsewhere.md"
        target.write_text("# Mira Vale, elsewhere\n", encoding="utf-8")
        (self.journal / "mira-vale-notes.md").unlink()
        self._symlink(self.journal / "mira-vale-notes.md", target)
        self.rename("--yes")
        self.assertTrue(os.path.islink(self.journal / "mira-vale-notes.md"))
        self.assertEqual(target.read_text(encoding="utf-8"), "# Mira Vale, elsewhere\n")

    def test_the_new_file_name_lowers_a_dotted_capital_to_a_plain_i(self):
        # "İ".lower() is "i" plus a combining dot: the dot goes, not into a hyphen.
        _need_unicode_file_names(self)
        self.rename("--yes", new="İpek")
        self.assertEqual(sorted(p.name for p in self.journal.iterdir()), ["ipek-notes.md"])

    def test_a_rename_to_a_name_without_latin_letters_never_overwrites(self):
        _need_unicode_file_names(self)
        (self.journal / "зоя-notes.md").write_text("# Her own notes\n", encoding="utf-8")
        out = self.rename("--yes", new="Зоя")
        self.assertIn("journal/зоя-notes.md already exists", out)
        self.assertEqual((self.journal / "зоя-notes.md").read_text(encoding="utf-8"), "# Her own notes\n")
        self.assertIn("The miller owes us.",
                      (self.journal / "mira-vale-notes.md").read_text(encoding="utf-8"))

    def test_notes_already_kept_under_the_new_name_are_never_overwritten(self):
        (self.journal / "ann-lee-notes.md").write_text("# Ann's own notes\n", encoding="utf-8", newline="\n")
        out = self.rename("--yes")
        self.assertIn("journal/ann-lee-notes.md already exists", out)
        self.assertEqual(self.text("Ann Lee"), "# Ann's own notes\n")
        self.assertIn("The miller owes us.",
                      (self.journal / "mira-vale-notes.md").read_text(encoding="utf-8"))


class TokenTests(_JournalCase):
    TOKEN = "t" * 64

    def test_without_a_token_only_this_machine_may_ask(self):
        # A page on another site can point its own name at 127.0.0.1 (DNS
        # rebinding): the browser then treats the display as that site, CORS
        # or not. The Host header still carries the other site's name.
        (self.journal / "ann-lee-notes.md").write_text("The miller owes us.\n", encoding="utf-8")
        with mock.patch.object(self.m, "_lan_token", None):
            for host in ("localhost:5001", "127.0.0.1:5001", "[::1]:5001", "LOCALHOST"):
                with self.subTest(host=host):
                    self.assertEqual(self.notes("Ann Lee", {"Host": host}).status_code, 200)
            for host in ("elsewhere.example:5001", "elsewhere.example", "127.0.0.1.elsewhere.example",
                         "localhost.elsewhere.example:5001"):
                with self.subTest(host=host):
                    r = self.notes("Ann Lee", {"Host": host})
                    self.assertEqual(r.status_code, 403)
                    self.assertNotIn("miller", r.get_data(as_text=True))
        # With a token (LAN mode) phones ask by the machine's LAN address.
        with mock.patch.object(self.m, "_lan_token", self.TOKEN):
            r = self.notes("Ann Lee", {"Host": "192.168.1.20:5001", "X-DND-Token": self.TOKEN})
            self.assertEqual(r.status_code, 200)

    def test_in_lan_mode_notes_need_the_token(self):
        (self.journal / "ann-lee-notes.md").write_text("The miller owes us.\n", encoding="utf-8")
        with mock.patch.object(self.m, "_lan_token", self.TOKEN):
            for headers in ({}, {"X-DND-Token": ""}, {"X-DND-Token": "x" * 64}):
                with self.subTest(headers=headers):
                    r = self.notes("Ann Lee", headers)
                    self.assertEqual(r.status_code, 403)
                    self.assertNotIn("miller", r.get_data(as_text=True))
            r = self.notes("Ann Lee", {"X-DND-Token": self.TOKEN})
            self.assertEqual(r.status_code, 200)
            self.assertIn("miller", r.get_data(as_text=True))

    def test_localhost_mode_needs_no_token(self):
        (self.journal / "ann-lee-notes.md").write_text("The miller owes us.\n", encoding="utf-8")
        with mock.patch.object(self.m, "_lan_token", None):
            self.assertIn("miller", self.text("Ann Lee"))


SKILL = ROOT / "skills" / "dnd"


def _doc(name: str) -> str:
    return (SKILL / name).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start: nxt if nxt != -1 else len(text)]


class JournalDocsTests(unittest.TestCase):
    """The DM is told what players see, so nothing hidden is written there."""

    @classmethod
    def setUpClass(cls):
        cls.skill = _doc("SKILL.md")
        cls.rule = _section(cls.skill, "## Player journal")

    def test_the_folder_rule(self):
        self.assertIn("`journal/` in the campaign folder is **player-visible**", self.rule)
        self.assertIn("Hidden prep", self.rule)
        self.assertIn("never goes in `journal/`", self.rule)
        self.assertIn("a `dm/` folder", self.rule)
        # Only what this change serves: maps come with their own change.
        self.assertNotIn("maps/", self.rule)

    def test_character_sheets_are_readable_on_any_phone_too(self):
        self.assertIn("Every character sheet in `characters/` can be read on any phone too", self.rule)
        self.assertIn("so a secret never goes in a sheet", self.rule)

    def test_hidden_parts_go_in_obsidian_comments(self):
        self.assertIn("`%% … %%`", self.rule)
        self.assertIn("An unclosed `%%` hides the rest of the file", self.rule)
        self.assertIn("Every `%%` starts or ends a hidden part, even inside code, so don't write `%%` "
                      "in a journal file except to hide something", self.rule)

    def test_the_notes_belong_to_the_player(self):
        self.assertIn("`journal/<character>-notes.md`", self.rule)
        self.assertIn("`journal/ann-lee-notes.md`", self.rule)
        self.assertIn("write in it only when that player asks", self.rule)

    def test_notes_are_visible_to_the_table(self):
        self.assertIn("Notes are visible to the table", self.rule)
        self.assertIn("goes in `dm/` or `state.md → ## DM Notes`, or inside `%% … %%`", self.rule)
        self.assertIn("## DM Notes", _doc("templates/state.md"))

    def test_the_notes_file_starts_from_a_template(self):
        self.assertIn("`${CLAUDE_SKILL_DIR}/templates/character-notes.md`", self.rule)
        template = _doc("templates/character-notes.md")
        self.assertIn("Everyone at the table can see them", template)
        self.assertIn("Write in it only when they ask", template)

    def test_the_directory_layout_lists_the_journal(self):
        layout = _section(self.skill, "## Directory Layout")
        self.assertIn("journal/<character>-notes.md", layout)
        self.assertIn("player-visible", layout)

    def test_a_new_campaign_gets_a_journal_folder(self):
        new = _section(_doc("SKILL-commands.md"), "## `/dm:dnd new")
        self.assertIn("~/.claude/dnd/campaigns/<name>/journal", new)

    def test_the_rename_command_says_the_notes_move(self):
        rename = _section(_doc("SKILL-commands.md"), "## `/dm:dnd npc rename")
        self.assertIn("`journal/<name>-notes.md`, moves to the new name with it", rename)
        self.assertIn("the old file stays and the script says so", rename)


if __name__ == "__main__":
    unittest.main()
