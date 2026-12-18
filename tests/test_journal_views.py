"""The journal's Events, Prices and Maps reach the screens, and nothing hidden does.

WHY
===
Mid-session a player looks up a past event, a price or a map. The journal
already serves each player's notes from fixed files in the campaign's
`journal/` folder (test_journal_notes.py). This adds the shared references:

- `journal/events.md`, one plain line per event, newest last;
- `journal/prices.md`, prices for places the party visited or heard of;
- the images under `<campaign>/maps/`, listed as a tree, one folder per
  module or encounter.

They go through the same reader as the notes: fixed names only, no symlinks,
and every Obsidian comment (`%% … %%`) stripped before the file leaves the
machine. Maps follow the folder rule too: only images under `maps/` are ever
listed or served; hidden maps live in `dm/`.
"""
from __future__ import annotations

import builtins
import errno
import io
import os
import pathlib
import shutil
import socket
import sys
import unittest
from unittest import mock
from urllib.parse import quote

from tests.test_journal_notes import _JournalCase


class EventsAndPricesRouteTests(_JournalCase):
    def get(self, route: str, headers=None):
        return self.client.get(route, headers=headers or {})

    def test_events_are_served_from_the_journal_without_hidden_parts(self):
        (self.journal / "events.md").write_text(
            "# Events\nReached the ford.\nThe ferryman took 2 sp.%% He is the smuggler. %%\n",
            encoding="utf-8")
        r = self.get("/journal/events")
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_data(as_text=True)
        self.assertIn("Reached the ford.", body)
        self.assertIn("The ferryman took 2 sp.", body)
        self.assertNotIn("smuggler", body)
        self.assertEqual(r.headers.get("Content-Type"), "text/markdown; charset=utf-8")
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")

    def test_prices_are_served_with_unvisited_stock_hidden(self):
        (self.journal / "prices.md").write_text(
            "# Prices\n## The general store\n| Item | Price |\n|---|---|\n| Rope | 1 gp |\n"
            "%%\n## The smugglers' cellar\n| Poison | 100 gp |\n%%\n",
            encoding="utf-8")
        r = self.get("/journal/prices")
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_data(as_text=True)
        self.assertIn("| Rope | 1 gp |", body)
        self.assertNotIn("cellar", body)
        self.assertNotIn("Poison", body)

    def test_missing_files_are_404(self):
        for route in ("/journal/events", "/journal/prices"):
            with self.subTest(route=route):
                self.assertEqual(self.get(route).status_code, 404)


SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="30"><rect width="40" height="30"/></svg>\n'
# A 1×1 PNG.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cfc0f01f0005000201e5273de4"
    "0000000049454e44ae426082")


class _MapsCase(_JournalCase):
    def setUp(self):
        super().setUp()
        self.maps = self.camp / "maps"

    def put(self, rel: str, data=SVG):
        # Bytes as given: the route serves a map byte for byte, and a text
        # write would turn "\n" into "\r\n" on Windows.
        path = self.camp / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def symlink(self, link, target, is_dir=False):
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(target, link, target_is_directory=is_dir)
        except (OSError, NotImplementedError) as e:   # Windows without the privilege
            self.skipTest(f"cannot create a symlink here: {e}")

    def listed(self, headers=None) -> list:
        r = self.client.get("/journal/maps", headers=headers or {})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        return [m["path"] for m in r.get_json()]


class MapsListTests(_MapsCase):
    def test_the_images_under_maps_are_listed_as_a_tree(self):
        self.put("maps/region.svg")
        self.put("maps/town.png", PNG)
        self.put("maps/Act 1/cave.svg")
        self.put("maps/Act 1/goblin-camp/camp.webp", PNG)
        r = self.client.get("/journal/maps")
        items = r.get_json()
        self.assertEqual([m["path"] for m in items],
                         ["Act 1/cave.svg", "Act 1/goblin-camp/camp.webp", "region.svg", "town.png"])
        self.assertEqual([m["name"] for m in items], ["cave", "camp", "region", "town"])
        self.assertTrue(all(isinstance(m["mtime"], (int, float)) for m in items))

    def test_nothing_but_images_under_maps_is_listed(self):
        self.put("maps/region.svg")
        for rel in ("map.svg", "world-map.png",            # beside the campaign files
                    "dm/ambush.svg", "dm/maps/vault.svg",  # hidden maps
                    "journal/route.svg",
                    "maps/notes.md", "maps/plan.svg.txt", "maps/region.html",   # not images
                    "maps/.draft.svg", "maps/.old/region.svg"):                 # hidden files
            self.put(rel)
        self.assertEqual(self.listed(), ["region.svg"])

    @unittest.skipIf(sys.platform == "win32", "a colon or backslash is no name character on Windows")
    def test_a_colon_or_backslash_is_part_of_a_name_where_the_os_allows_it(self):
        # On Linux and macOS ":" and "\\" are ordinary name characters (Finder
        # stores "Day 1/2" as "Day 1:2"): such maps are listed and served.
        self.put("maps/Act 1: The Ford/cave.svg")
        self.put("maps/Day 1\\2.svg")
        self.assertEqual(self.listed(), ["Act 1: The Ford/cave.svg", "Day 1\\2.svg"])
        for rel in self.listed():
            with self.subTest(rel=rel):
                r = self.client.get("/journal/map/" + quote(rel))
                self.assertEqual(r.status_code, 200, r.data)

    def test_symlinks_are_not_followed(self):
        self.put("maps/region.svg")
        self.put("dm/ambush.svg")
        self.symlink(self.maps / "ambush.svg", self.camp / "dm" / "ambush.svg")
        self.symlink(self.maps / "hidden", self.camp / "dm", is_dir=True)
        self.assertEqual(self.listed(), ["region.svg"])

    def test_a_symlinked_maps_folder_lists_nothing(self):
        self.put("dm/ambush.svg")
        self.symlink(self.maps, self.camp / "dm", is_dir=True)
        self.assertEqual(self.listed(), [])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes here")
    def test_a_named_pipe_is_not_a_map(self):
        self.put("maps/region.svg")
        os.mkfifo(self.maps / "pipe.svg")
        self.assertEqual(self.listed(), ["region.svg"])
        self.assertEqual(self.client.get("/journal/map/pipe.svg").status_code, 404)

    def test_a_folder_named_like_an_image_is_a_folder_not_a_map(self):
        self.put("maps/region.svg")
        (self.maps / "empty.svg").mkdir()
        self.put("maps/Act 1.png/cave.svg")
        self.assertEqual(self.listed(), ["Act 1.png/cave.svg", "region.svg"])
        for rel in ("empty.svg", "Act 1.png"):
            with self.subTest(rel=rel):
                r = self.client.get("/journal/map/" + quote(rel))
                self.assertEqual(r.status_code, 404, r.data)
        self.assertEqual(self.client.get("/journal/map/" + quote("Act 1.png/cave.svg")).status_code, 200)

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and sys.platform != "win32", "no UNIX sockets here")
    def test_a_socket_is_not_a_map(self):
        self.put("maps/region.svg")
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        here = os.getcwd()
        os.chdir(self.maps)                  # a short path: socket paths are short
        try:
            sock.bind("socket.svg")
        except OSError as e:
            self.skipTest(f"cannot bind a socket here: {e}")
        finally:
            os.chdir(here)
        self.assertEqual(self.listed(), ["region.svg"])
        self.assertEqual(self.client.get("/journal/map/socket.svg").status_code, 404)

    @unittest.skipUnless(sys.platform == "win32", "junctions are a Windows feature")
    def test_junctions_are_not_followed(self):
        # A junction is no symlink to os.path.islink(), so only the real path
        # shows that it leads out of maps/.
        import _winapi
        self.put("maps/region.svg")
        self.put("dm/ambush.svg")
        _winapi.CreateJunction(str(self.camp / "dm"), str(self.maps / "hidden"))
        self.assertEqual(self.listed(), ["region.svg"])
        self.assertEqual(self.client.get("/journal/map/hidden/ambush.svg").status_code, 404)
        os.rmdir(self.maps / "hidden")
        shutil.rmtree(self.maps)
        _winapi.CreateJunction(str(self.camp / "dm"), str(self.maps))
        self.assertEqual(self.listed(), [])

    def test_no_maps_or_no_campaign_is_an_empty_list(self):
        self.assertEqual(self.listed(), [])
        self.put("maps/region.svg")
        pathlib.Path(self.m.CAMP_FILE).write_text("", encoding="utf-8")
        self.assertEqual(self.listed(), [])


class MapRouteTests(_MapsCase):
    HIDDEN = "HIDDEN-PREP"

    def map(self, rel: str, headers=None):
        return self.client.get("/journal/map/" + quote(rel), headers=headers or {})

    def test_a_listed_map_is_served_as_an_image_that_cannot_run_anything(self):
        self.put("maps/Act 1/cave.svg")
        self.put("maps/town.png", PNG)
        for rel, mime, data in (("Act 1/cave.svg", "image/svg+xml", SVG.encode()),
                                ("town.png", "image/png", PNG)):
            with self.subTest(rel=rel):
                r = self.map(rel)
                self.assertEqual(r.status_code, 200, r.data)
                self.assertEqual(r.data, data)
                self.assertTrue(r.headers["Content-Type"].startswith(mime), r.headers["Content-Type"])
                self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(r.headers.get("Cache-Control"), "no-store")
                # An SVG opened on its own is a document: no script, no
                # outside request, and an opaque origin.
                csp = r.headers.get("Content-Security-Policy", "")
                self.assertIn("default-src 'none'", csp)
                self.assertIn("sandbox", csp)
                self.assertNotIn("script-src", csp)

    def test_another_site_cannot_embed_a_map(self):
        # Without a token (localhost mode) the Host check passes for any page
        # the DM has open, and an <img> needs no CORS: its load or error would
        # tell another site which map names exist. Only the display's own
        # pages may load one.
        self.put("maps/Act 1/cave.svg")
        r = self.map("Act 1/cave.svg")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.headers.get("Cross-Origin-Resource-Policy"), "same-origin")

    def test_only_listed_maps_are_served(self):
        self.put("maps/region.svg")
        for rel in ("state.md", "npcs.md", "world.md", "secrets.md", "dm/ambush.svg", "map.svg",
                    "journal/events.md", "maps/notes.md", "maps/.draft.svg", "maps/region.html",
                    "maps/.old/region.svg"):
            self.put(rel, f"<svg>{self.HIDDEN} {rel}</svg>")
        self.symlink(self.maps / "linked.svg", self.camp / "dm" / "ambush.svg")
        self.symlink(self.maps / "hidden", self.camp / "dm", is_dir=True)
        self.assertEqual(self.map("region.svg").status_code, 200)    # the control
        raw = ["/journal/map/" + p for p in (
            "notes.md", ".draft.svg", ".old/region.svg", "region.html", "linked.svg", "hidden/ambush.svg",
            "region.svg%00.md", "C:region.svg", "region.svg:secret", "%5Cregion.svg", ".%2Fregion.svg",
            "../state.md", "..%2Fstate.md", "%2e%2e%2fstate.md", "..%5Cstate.md",
            "%252e%252e%252fstate.md", "../dm/ambush.svg", "..%2Fdm%2Fambush.svg",
            "../map.svg", "maps/region.svg", "./region.svg", "region.svg/",
            "../journal/events.md", quote(str(self.camp / "dm" / "ambush.svg"), safe=""),
            "/" + str(self.camp / "dm" / "ambush.svg").lstrip("/"))]
        raw += ["/journal/maps/../state.md", "/journal/%2e%2e/state.md", "/journal/map/"]
        for path in raw:
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertNotEqual(r.status_code, 200)
                self.assertNotIn(self.HIDDEN, r.get_data(as_text=True))

    @unittest.skipIf(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs a file its owner can't read")
    def test_a_read_error_is_an_error_not_a_missing_map(self):
        self.put("maps/region.svg")
        os.chmod(self.maps / "region.svg", 0)
        self.addCleanup(os.chmod, self.maps / "region.svg", 0o644)
        self.assertEqual(self.listed(), ["region.svg"])
        r = self.map("region.svg")
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.get_data(as_text=True), "Read error")

    def _swap_before_read(self, folder: pathlib.Path):
        """Replace `folder` by a link to dm/ when the reader first opens
        anything under maps/: after every check made before the read."""
        real_os_open, real_open = os.open, builtins.open
        maps = os.path.realpath(self.maps)
        swapped = []

        def swap(path):
            if (not swapped and isinstance(path, (str, os.PathLike)) and os.path.isabs(path)
                    and os.path.realpath(path).startswith(maps)):
                swapped.append(folder)               # once: rmtree opens paths too
                shutil.rmtree(folder)
                os.symlink(self.camp / "dm", folder, target_is_directory=True)

        def os_open(path, *args, **kwargs):
            swap(path)
            return real_os_open(path, *args, **kwargs)

        def py_open(path, *args, **kwargs):
            swap(path)
            return real_open(path, *args, **kwargs)
        return mock.patch("os.open", os_open), mock.patch("builtins.open", py_open), swapped

    def test_a_folder_swapped_for_a_link_mid_request_is_not_followed(self):
        # Both readers: the one that walks open folders, and the portable one
        # used where the OS can't (Windows), which checks every path part.
        cases = [(name, portable) for portable in (False, True) for name in ("Act 1", "")]
        for name, portable in cases:
            with self.subTest(folder=name or "maps/", portable=portable), \
                    mock.patch.object(self.m, "_JOURNAL_DIR_FD", self.m._JOURNAL_DIR_FD and not portable):
                shutil.rmtree(self.camp, ignore_errors=True)
                self.journal.mkdir(parents=True)
                self.put("maps/Act 1/cave.svg")
                self.put("dm/cave.svg", f"<svg>{self.HIDDEN}</svg>")
                self.put("dm/Act 1/cave.svg", f"<svg>{self.HIDDEN}</svg>")
                try:
                    os.symlink(self.camp / "dm" / "x", self.camp / "probe")
                    os.unlink(self.camp / "probe")
                except (OSError, NotImplementedError) as e:
                    self.skipTest(f"cannot create a symlink here: {e}")
                p1, p2, swapped = self._swap_before_read(self.maps / name if name else self.maps)
                with p1, p2:
                    r = self.map("Act 1/cave.svg")
                self.assertTrue(swapped)                 # the swap happened
                self.assertEqual(r.status_code, 404)
                self.assertNotIn(self.HIDDEN, r.get_data(as_text=True))

    def test_serving_a_map_reads_that_map_not_the_whole_tree(self):
        # The listing walks every folder; a map is read from its own path,
        # so serving one lists no folder at all.
        for i in range(3):
            self.put(f"maps/Act {i}/cave.svg")
        with mock.patch("os.scandir", side_effect=AssertionError("listed a folder")), \
                mock.patch("os.listdir", side_effect=AssertionError("listed a folder")):
            r = self.map("Act 1/cave.svg")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, SVG.encode())

    def test_the_folder_checked_is_the_folder_read(self):
        # The campaign switches (push_stats.py --set-campaign) right after
        # the request first reads it: the map still comes from one campaign.
        self.put("maps/cave.svg")
        (self.camp.parent / "other" / "journal").mkdir(parents=True)
        camp_file = os.path.realpath(self.m.CAMP_FILE)
        real_open = builtins.open
        switched = []

        def read_then_switch(path, *args, **kwargs):
            f = real_open(path, *args, **kwargs)
            if (not switched and isinstance(path, (str, os.PathLike))
                    and os.path.realpath(path) == camp_file):
                switched.append(True)
                with f:
                    name = f.read()
                with real_open(camp_file, "w", encoding="utf-8") as w:
                    w.write("other")
                return io.StringIO(name)
            return f
        with mock.patch("builtins.open", read_then_switch):
            r = self.map("cave.svg")
        self.assertTrue(switched)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, SVG.encode())

    def _fail_open(self, name, code):
        """os.open raising `code` when it opens `name` (maps/ for "")."""
        real_open = os.open
        top = os.path.realpath(self.maps)

        def fail(path, *args, **kwargs):
            p = os.fspath(path)
            if (p == name and "dir_fd" in kwargs) or (name == "" and os.path.isabs(p)
                                                      and os.path.realpath(p) == top):
                raise OSError(code, os.strerror(code), p)
            return real_open(path, *args, **kwargs)
        return mock.patch("os.open", fail)

    def test_a_maps_folder_that_cant_be_opened_is_an_error(self):
        if not self.m._JOURNAL_DIR_FD:
            self.skipTest("this reader resolves paths instead of opening the folder")
        self.put("maps/region.svg")
        with self._fail_open("", errno.EACCES):
            r = self.map("region.svg")
        self.assertEqual(r.status_code, 500)

    def test_a_link_refused_the_bsd_way_is_a_missing_map(self):
        # O_NOFOLLOW on a link fails with ELOOP on Linux and macOS, EMLINK
        # on FreeBSD and EFTYPE on NetBSD.
        if not self.m._JOURNAL_DIR_FD:
            self.skipTest("this reader resolves paths instead of opening the folder")
        self.put("maps/region.svg")
        for name in ("ELOOP", "EMLINK", "EFTYPE"):
            if not hasattr(errno, name):
                continue
            with self.subTest(errno=name), self._fail_open("region.svg", getattr(errno, name)):
                self.assertEqual(self.map("region.svg").status_code, 404)

    def test_a_name_no_disk_could_hold_is_a_missing_map(self):
        self.put("maps/region.svg")
        # "Höhle.svg": where file names are ASCII (a C locale, as in CI's
        # locale job) Python can't even encode it.
        names = ["a" * 300 + ".svg", "Act 1/" + "b" * 300 + "/cave.svg", "Höhle.svg"]
        if sys.platform == "win32":
            names += ["a*.svg", 'a"b.svg', "a<b>.svg", "a|b.svg", "a?.svg"]
        for rel in names:
            with self.subTest(rel=rel[:20]):
                self.assertEqual(self.map(rel).status_code, 404)

    @staticmethod
    def _windows_error(winerror: int, strerror: str, filename: str) -> OSError:
        """An OSError as Python raises it on Windows, on any OS: it carries
        the Windows error code, and errno EINVAL, which CPython gives every
        code its table lacks."""
        e = OSError(errno.EINVAL, strerror, filename)
        e.winerror = winerror
        return e

    def _status_when_refused(self, name, error, portable):
        """The status of GET `name` while os.open and os.lstat raise `error`
        for any path whose last part is `name`, read by the reader that
        walks open folders or, if `portable`, by the one Windows uses."""
        def refusing(real):
            def call(path, *args, **kwargs):
                if os.path.basename(os.fspath(path)) == name:
                    raise error
                return real(path, *args, **kwargs)
            return call
        with mock.patch("os.open", refusing(os.open)), mock.patch("os.lstat", refusing(os.lstat)), \
                mock.patch.object(self.m, "_JOURNAL_DIR_FD", self.m._JOURNAL_DIR_FD and not portable):
            return self.map(name).status_code

    def test_a_name_the_os_refuses_is_a_missing_map(self):
        # Each OS refuses a name no disk could hold its own way: Linux and
        # macOS say ENAMETOOLONG, or EINVAL where a disk refuses a character;
        # Windows says ERROR_INVALID_NAME (123, errno EINVAL) for a name over
        # 255 characters; and where file names are ASCII (a C locale) Python
        # can't encode a name with an accent. Both readers.
        self.put("maps/region.svg")
        long_name = "a" * 300 + ".svg"
        refusals = [
            ("Windows", long_name,
             self._windows_error(123, "The filename, directory name, or volume label syntax is incorrect",
                                 long_name)),
            ("a C locale", "Höhle.svg", UnicodeEncodeError("ascii", "Höhle.svg", 1, 2, "ordinal not in range(128)")),
        ]
        if os.name != "nt":   # Windows refuses a character with ERROR_INVALID_NAME, as above
            refusals.append(("a disk that refuses a character", "a?b.svg",
                             OSError(errno.EINVAL, "Invalid argument", "a?b.svg")))
        for (where, name, error), portable in [(r, p) for r in refusals for p in (False, True)]:
            with self.subTest(refused_as_on=where, portable=portable):
                self.assertEqual(self._status_when_refused(name, error, portable), 404)

    def test_another_windows_error_is_an_error_not_a_missing_map(self):
        # CPython gives every Windows error code its table lacks errno EINVAL:
        # a network share that dropped (ERROR_NETNAME_DELETED, 64) is no
        # deleted map, and says so.
        self.put("maps/region.svg")
        dropped = self._windows_error(64, "The specified network name is no longer available", "region.svg")
        for portable in (False, True):
            with self.subTest(portable=portable):
                self.assertEqual(self._status_when_refused("region.svg", dropped, portable), 500)

    def test_a_map_replaced_by_a_symlink_is_not_followed(self):
        self.put("dm/ambush.svg", f"<svg>{self.HIDDEN}</svg>")
        self.put("maps/region.svg")
        self.assertEqual(self.map("region.svg").status_code, 200)
        os.unlink(self.maps / "region.svg")
        self.symlink(self.maps / "region.svg", self.camp / "dm" / "ambush.svg")
        r = self.map("region.svg")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(self.HIDDEN, r.get_data(as_text=True))


class TokenTests(_MapsCase):
    TOKEN = "t" * 64
    ROUTES = ("/journal/events", "/journal/prices", "/journal/maps", "/journal/map/region.svg")

    def setUp(self):
        super().setUp()
        (self.journal / "events.md").write_text("Reached the ford.\n", encoding="utf-8")
        (self.journal / "prices.md").write_text("Rope: 1 gp\n", encoding="utf-8")
        self.put("maps/region.svg")

    def test_in_lan_mode_every_route_needs_the_token(self):
        with mock.patch.object(self.m, "_lan_token", self.TOKEN):
            for route in self.ROUTES:
                for headers in ({}, {"X-DND-Token": ""}, {"X-DND-Token": "x" * 64}):
                    with self.subTest(route=route, headers=headers):
                        r = self.client.get(route, headers=headers)
                        self.assertEqual(r.status_code, 403)
                        for leak in ("ford", "Rope", "region", "<svg"):
                            self.assertNotIn(leak, r.get_data(as_text=True))
                with self.subTest(route=route, token="valid"):
                    self.assertEqual(self.client.get(route, headers={"X-DND-Token": self.TOKEN}).status_code, 200)

    def test_localhost_mode_needs_no_token(self):
        with mock.patch.object(self.m, "_lan_token", None):
            for route in self.ROUTES:
                with self.subTest(route=route):
                    self.assertEqual(self.client.get(route).status_code, 200)

    def test_without_a_token_only_this_machine_may_ask(self):
        # A page on another site can point its own name at 127.0.0.1 (DNS
        # rebinding); the Host header still carries the other site's name.
        with mock.patch.object(self.m, "_lan_token", None):
            for route in self.ROUTES:
                with self.subTest(route=route, host="127.0.0.1:5001"):
                    self.assertEqual(self.client.get(route, headers={"Host": "127.0.0.1:5001"}).status_code, 200)
                for host in ("elsewhere.example:5001", "127.0.0.1.elsewhere.example"):
                    with self.subTest(route=route, host=host):
                        r = self.client.get(route, headers={"Host": host})
                        self.assertEqual(r.status_code, 403)
                        for leak in ("ford", "Rope", "region", "<svg"):
                            self.assertNotIn(leak, r.get_data(as_text=True))

    def test_another_web_page_gets_no_cors_header(self):
        # Without a token, only the browser's same-origin rule keeps another
        # site's page from reading these; the phone's page is same-origin.
        with mock.patch.object(self.m, "_lan_token", None):
            for route in self.ROUTES:
                with self.subTest(route=route):
                    r = self.client.get(route, headers={"Origin": "http://elsewhere.example"})
                    self.assertEqual(r.status_code, 200)
                    self.assertNotIn("Access-Control-Allow-Origin", r.headers)
                    pre = self.client.options(route, headers={"Origin": "http://elsewhere.example",
                                                              "Access-Control-Request-Method": "GET"})
                    self.assertNotIn("Access-Control-Allow-Origin", pre.headers)



SKILL = pathlib.Path(__file__).resolve().parent.parent / "skills" / "dnd"


def _doc(name: str) -> str:
    return (SKILL / name).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start: nxt if nxt != -1 else len(text)]


def _readme() -> str:
    return (SKILL.parent.parent / "README.md").read_text(encoding="utf-8")


def _bullet(text: str, lead: str) -> str:
    start = text.index(lead)
    nxt = text.find("\n- ", start)
    return text[start: nxt if nxt != -1 else len(text)]


class JournalViewsDocsTests(unittest.TestCase):
    """The DM is told what goes in each shared journal file, so the views fill."""

    @classmethod
    def setUpClass(cls):
        cls.skill = _doc("SKILL.md")
        cls.rule = _section(cls.skill, "## Player journal")

    def test_events_are_written_at_the_micro_save_not_every_turn(self):
        # A turn pays no extra write: events wait for the continuity
        # micro-save, and with `autosave: off` for /dm:dnd save, so the
        # Events view still fills.
        events = _bullet(self.rule, "- **Events**")
        self.assertIn("`journal/events.md`", events)
        self.assertIn("one plain line per event the party witnessed or learned, newest last", events)
        self.assertIn("at each micro-save and `/dm:dnd save`", events)
        self.assertNotIn("the turn it happens", events)
        micro_save = _bullet(self.skill, "- **Continuity micro-save (autosave).**")
        self.assertIn("append the party's new events to `journal/events.md`", micro_save)
        # The autosave hook's cadence checkpoint asks for the same flush.
        reason = " ".join(_doc("scripts/autosave_checkpoint.py")
                          .partition("CHECKPOINT_REASON = (")[2].partition("\n)")[0]
                          .replace('"', "").split())
        self.assertIn("append the party's new events to journal/events.md (one plain line each, "
                      "only what they witnessed or learned)", reason)
        save = _section(_doc("SKILL-commands.md"), "## `/dm:dnd save`")
        self.assertIn("**Journal events:** append to `journal/events.md` every event of this session "
                      "that has no line there yet", save)
        template = _doc("templates/journal/events.md")
        self.assertIn("added at each continuity micro-save", template)
        self.assertNotIn("the turn it happens", template)
        # What the party didn't see stays out of a file the players read.
        self.assertIn("only what the party witnessed or learned goes here", template)
        self.assertIn("`state.md → ## Faction Moves` or `## DM Notes`", template)
        state = _doc("templates/state.md")
        self.assertIn("## Faction Moves", state)
        self.assertIn("## DM Notes", state)

    def test_prices_the_party_knows(self):
        prices = _bullet(self.rule, "- **Prices**")
        self.assertIn("`journal/prices.md`", prices)
        self.assertIn("prices the party knows", prices)
        self.assertIn("stock they haven't seen yet stays inside `%% … %%`", prices)
        # The layout and the unvisited-shop example live in the file itself.
        template = _doc("templates/journal/prices.md")
        self.assertIn("one section per shop or place", template)
        self.assertIn("a shop they haven't visited, or stock they haven't seen", template)

    def test_maps_and_what_the_players_see_of_them(self):
        maps = _bullet(self.rule, "- **Maps**")
        self.assertIn("(SVG, PNG, JPEG, WebP) go in `maps/<module>/<encounter>/`", maps)
        # A map is served byte for byte: a comment, a hidden layer or the
        # metadata in an SVG reaches the players, and %% hides nothing there.
        self.assertIn("Players see the whole file and its path, and `%% … %%` doesn't apply", maps)
        self.assertIn("a map they mustn't see yet, or one with secrets, goes in `dm/`", maps)
        readme = _doc("display/README.md")
        self.assertIn("The whole map file reaches the players, byte for byte", readme)
        self.assertIn("an SVG's comments, hidden layers (`display:none`), `<desc>` and `<metadata>` included", readme)
        self.assertIn("Map file and folder names are shown too, so a spoiler never goes in a path", readme)

    def test_skill_md_says_only_what_the_dm_needs_at_the_table(self):
        # SKILL.md loads for every player every session: the journal files
        # take a few short rules there, and the detail lives in
        # display/README.md and the templates.
        rules = "".join(_bullet(self.rule, lead) for lead in (
            "- **Events**", "- **Prices**", "- **Maps**", "- **A missing journal file**"))
        self.assertLessEqual(len(rules.split()), 90, rules)
        self.assertLessEqual(len(_bullet(self.rule, "- **Maps**").split()), 40)
        self.assertNotIn("Journal panel", self.skill)
        # The events, prices and maps show on the shared screen as well as
        # the phones, so the rule names both.
        self.assertIn("`journal/` and `maps/` in the campaign folder are **player-visible**, "
                      "on the shared screen or the players' phones.", self.rule)
        readme = _doc("display/README.md")
        self.assertIn("The shared screen shows the same three in its **Journal** panel (the ❦ button), never the notes",
                      _readme())
        self.assertIn("**Journal: Events, Prices and Maps (shared screen and phones):**", readme)

    def test_the_files_start_from_templates(self):
        self.assertIn("- **A missing journal file** starts from `${CLAUDE_SKILL_DIR}/templates/journal/`.",
                      self.rule)
        events = _doc("templates/journal/events.md")
        self.assertTrue(events.startswith("# Events\n"))
        self.assertIn("One plain line per event, newest last", events)
        prices = _doc("templates/journal/prices.md")
        self.assertTrue(prices.startswith("# Prices\n"))
        # The template's guidance and example never reach a screen.
        body = prices[len("# Prices\n"):].strip()
        self.assertTrue(body.startswith("%%") and body.endswith("%%"), body)

    def test_a_new_campaign_gets_the_journal_files_and_maps(self):
        new = _section(_doc("SKILL-commands.md"), "## `/dm:dnd new")
        self.assertIn("~/.claude/dnd/campaigns/<name>/maps", new)
        self.assertIn("`${CLAUDE_SKILL_DIR}/templates/journal/events.md`", new)
        self.assertIn("`${CLAUDE_SKILL_DIR}/templates/journal/prices.md`", new)

    def test_the_readme_layout_lists_them(self):
        layout = _readme()
        for entry in ("│   ├── events.md ", "│   └── prices.md ", "├── maps/ "):
            self.assertIn(entry, layout)


if __name__ == "__main__":
    unittest.main()
