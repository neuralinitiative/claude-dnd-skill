"""Character files written in Obsidian render cleanly on the phone's Sheet tab.

WHY
===
The phone's Sheet tab renders the character file (`/character/<name>`) with
the display's own small markdown renderer. Many tables keep their campaign
folder in Obsidian, and an Obsidian note carries syntax that renderer did not
know, so it leaked onto the sheet as clutter:

  * a YAML frontmatter block (`---` / `key: value` / `---`) became two rules
    with a run-on paragraph of keys between them;
  * a block ID (` ^some-id`) at the end of a line showed as text;
  * a wikilink showed its raw `[[target|label]]` brackets and target, and the
    `|` inside it split a table row into an extra cell;
  * a numbered list or a `>` quote ran together into one paragraph.

Driven through node: the renderer is cut out of the template and fed
markdown, and the test reads the HTML it returns, which is what the Sheet
tab puts on screen.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
HTML = ROOT / "skills" / "dnd" / "display" / "templates" / "index.html"
NODE = shutil.which("node")

#: The markdown renderer, from its header comment to the next section.
_SLICE = re.compile(
    r"(// Minimal markdown → HTML.*?)\n// ── Shared HTML-entity escape", re.S)


def _render(*docs: str) -> list:
    """Render each markdown document and return the HTML strings."""
    src = HTML.read_text(encoding="utf-8")
    m = _SLICE.search(src)
    if not m:
        raise AssertionError("markdown renderer not found in the template")
    script = (m.group(1) + "\nconsole.log(JSON.stringify("
              + json.dumps(list(docs)) + ".map(_renderMarkdown)));\n")
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                     encoding="utf-8") as f:
        f.write(script)
        path = f.name
    try:
        out = subprocess.run([NODE, path], capture_output=True, text=True,
                             encoding="utf-8", timeout=60)
    finally:
        pathlib.Path(path).unlink()
    if out.returncode != 0:
        raise AssertionError(out.stderr[:2000])
    return json.loads(out.stdout.strip().splitlines()[-1])


def _one(md: str) -> str:
    return _render(md)[0]


@unittest.skipUnless(NODE, "node not available")
class ObsidianMarkdownTests(unittest.TestCase):

    def test_frontmatter_is_dropped(self):
        html = _one("---\naliases: [Rook]\ntags: pc\n---\n# Mira Thorn\n\nA ranger.\n")
        self.assertEqual(html, "<h1>Mira Thorn</h1>\n<p>A ranger.</p>")

    def test_a_caret_number_is_text_not_a_block_id(self):
        # Block IDs in practice contain a letter or a dash (hand-written
        # names, or Obsidian's random six-character ones); a bare number
        # after a caret is far more likely a power, so it stays.
        self.assertEqual(_one("Blast area: 10 ft ^2"), "<p>Blast area: 10 ft ^2</p>")

    def test_a_sheet_that_opens_with_a_rule_keeps_its_content(self):
        # Only a block of "key: value" lines is frontmatter; a plain file
        # that starts with a --- rule renders as it always did.
        html = _one("---\n# Mira Thorn\n**HP** 30\n---\n## Skills\n")
        self.assertEqual(html, "<hr>\n<h1>Mira Thorn</h1>\n<p><strong>HP</strong> 30</p>\n<hr>\n<h2>Skills</h2>")

    def test_block_ids_are_hidden(self):
        # Obsidian anchors a line with " ^id" at its end, or with "^id" alone
        # on the next line; either way it is an address, not text.
        html = _one("Owes the ferryman 5 gp. ^debt-1\n\n- Took the oath ^oath\n\nSworn at dawn.\n^dawn\n")
        self.assertEqual(html, "<p>Owes the ferryman 5 gp.</p>\n<ul><li>Took the oath</li></ul>\n<p>Sworn at dawn.</p>")


@unittest.skipUnless(NODE, "node not available")
class WikilinkTests(unittest.TestCase):
    """A wikilink shows only its label, as plain text: never a link, never
    the target's path."""

    def test_an_aliased_link_shows_its_label(self):
        self.assertEqual(_one("Sworn to [[npcs/Old Garrow|the old ferryman]]."),
                         '<p>Sworn to <span class="wl">the old ferryman</span>.</p>')

    def test_a_bare_link_shows_the_file_name_without_its_folder(self):
        self.assertEqual(_render("[[npcs/Old Garrow]]", "[[Old Garrow.md]]"),
                         ['<p><span class="wl">Old Garrow</span></p>'] * 2)

    def test_a_link_to_a_heading_shows_the_heading(self):
        self.assertEqual(_one("See [[world#The Salt Road]]."),
                         '<p>See <span class="wl">The Salt Road</span>.</p>')

    def test_a_link_to_a_block_shows_the_file_name(self):
        self.assertEqual(_one("As agreed in [[sessions/Session 4#^oath]]."),
                         '<p>As agreed in <span class="wl">Session 4</span>.</p>')

    def test_a_label_is_text_never_markup(self):
        html = _one('[[x|<img src=x onerror="alert(1)">]] and [[<b>bold</b>]]')
        self.assertNotIn("<img", html)
        self.assertNotIn("<b>", html)
        self.assertNotIn("<a", html)
        self.assertIn('<span class="wl">&lt;img src=x onerror="alert(1)"&gt;</span>', html)

    def test_a_link_with_a_label_stays_in_its_table_cell(self):
        # Inside a table Obsidian writes the label bar escaped, as \|; an
        # unescaped | is common too. Neither may start a new cell.
        md = ("| Item | Bonded to |\n|---|---|\n"
              "| Sickle | [[npcs/Old Garrow\\|the ferryman]] |\n"
              "| Lantern | [[Mira Thorn|Mira]] |\n")
        self.assertEqual(_one(md),
                         "<table><thead><tr><th>Item</th><th>Bonded to</th></tr></thead><tbody>"
                         '<tr><td>Sickle</td><td><span class="wl">the ferryman</span></td></tr>'
                         '<tr><td>Lantern</td><td><span class="wl">Mira</span></td></tr>'
                         "</tbody></table>")

    def test_a_link_never_renders_empty(self):
        # An empty label falls back to the file name; a link to a block in
        # the same note has no file name, so it shows the block's name.
        self.assertEqual(_render("See [[npcs/Old Garrow|]].", "As sworn in [[#^oath]]."),
                         ['<p>See <span class="wl">Old Garrow</span>.</p>',
                          '<p>As sworn in <span class="wl">oath</span>.</p>'])

    def test_an_embed_shows_like_a_link(self):
        # ![[file]] embeds a file in Obsidian; the sheet names it instead.
        self.assertEqual(_one("![[art/portrait.png]] Mira"),
                         '<p><span class="wl">portrait.png</span> Mira</p>')

    def test_a_labelled_link_on_a_wrapped_line_stays_in_its_paragraph(self):
        # The | of a link label is not a table row: the sentence stays whole.
        self.assertEqual(_one("Mira swore an oath\nto [[npcs/Old Garrow|the old ferryman]] at dawn.\n"),
                         '<p>Mira swore an oath to <span class="wl">the old ferryman</span> at dawn.</p>')



@unittest.skipUnless(NODE, "node not available")
class BlockTests(unittest.TestCase):

    def test_a_numbered_list_renders_as_a_list(self):
        self.assertEqual(_one("1. Find the ferryman\n2. Pay the toll\n"),
                         "<ol><li>Find the ferryman</li><li>Pay the toll</li></ol>")

    def test_bullets_under_a_numbered_step_stay_inside_it(self):
        # Split into two lists, the second step would be numbered 1 again.
        md = "1. Cross the river\n   - by the ford\n   - or the ferry\n2. Make camp\n"
        self.assertEqual(_one(md),
                         "<ol><li>Cross the river<ul><li>by the ford</li><li>or the ferry</li></ul></li>"
                         "<li>Make camp</li></ol>")

    def test_a_quote_renders_as_a_blockquote(self):
        md = "> The river takes a coin\n> from every traveller.\n>\n> - ferryman's saying\n"
        self.assertEqual(_one(md),
                         "<blockquote>The river takes a coin<br>from every traveller.<br><br>"
                         "- ferryman's saying</blockquote>")

    def test_a_callout_shows_its_title_not_its_type_marker(self):
        # Obsidian callouts are quotes whose first line starts [!type].
        self.assertEqual(_render("> [!note] Oath\n> Sworn at dawn.\n", "> [!warning]-\n> Cursed.\n"),
                         ["<blockquote><strong>Oath</strong><br>Sworn at dawn.</blockquote>",
                          "<blockquote>Cursed.</blockquote>"])

    def test_a_list_or_quote_right_under_a_line_of_text_still_renders(self):
        self.assertEqual(_render("Plan:\n1. Rest\n2. Ride\n", "He said:\n> Go.\n"),
                         ["<p>Plan:</p>\n<ol><li>Rest</li><li>Ride</li></ol>",
                          "<p>He said:</p>\n<blockquote>Go.</blockquote>"])

    def test_a_list_cut_in_two_keeps_its_numbers(self):
        # A blank line between steps (a "loose" list), or a list that starts
        # past 1, must not renumber the steps from 1.
        self.assertEqual(_render("1. Cross the river\n\n2. Make camp\n", "3. Rest\n4. Ride\n"),
                         ['<ol><li>Cross the river</li></ol>\n<ol start="2"><li>Make camp</li></ol>',
                          '<ol start="3"><li>Rest</li><li>Ride</li></ol>'])


if __name__ == "__main__":
    unittest.main()
