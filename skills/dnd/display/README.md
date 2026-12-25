# DnD DM Display — Cinematic Spectator Screen

Renders your DM session as a cinematic full-screen display on a browser tab.
View it on a TV, iPad, tablet, phone, or second monitor — any device on your network.
You continue typing in the terminal as normal.

```
Terminal (you type here — claude runs directly, no wrapper needed)
    ↓ send.py calls (narration, dice, NPC dialogue, stat changes)
 Flask on http://localhost:5001
    ↓ SSE stream
 Browser tab (any device on your network)
    TV — Cast tab or screen mirror
    iPad / tablet — open in Safari or Chrome via LAN
    Second monitor — open http://localhost:5001 in a local window
```

---

## Setup

### 1. Install dependencies

```bash
cd ${CLAUDE_SKILL_DIR}/display
pip3 install -r requirements.txt
```

### 2. Start the Flask server

```bash
# Localhost only (default) — HTTP, auto-kills any previous instance
bash ${CLAUDE_SKILL_DIR}/display/start-display.sh

# LAN mode — HTTP, accessible from phones, tablets, other devices on your network
bash ${CLAUDE_SKILL_DIR}/display/start-display.sh --lan

# LAN mode with TLS — HTTPS, for public or untrusted networks
bash ${CLAUDE_SKILL_DIR}/display/start-display.sh --lan --tls
```

**HTTP is the default.** No certificate warnings — guests and new devices connect instantly
with no setup required. This is the recommended mode for home and trusted networks.

**`--tls` is an explicit opt-in** for public or untrusted networks. When `--tls` is used:
- A self-signed certificate is auto-generated (10-year validity, LAN IP in SAN)
- A plain HTTP server starts on `:8080` so devices can download `cert.pem`
- Full per-platform install instructions are printed to the CLI (iOS, Android, Mac)

In LAN mode a token is generated and stored at `.token`. `send.py`, `push_stats.py` and
`autorun_wait.py` send it whenever that file exists. A localhost-mode server checks no token,
so they also work when there is none.

**Port.** The display listens on port 5001 by default. To use another one, set
`DND_DISPLAY_PORT` in the environment Claude Code runs in (for example
`export DND_DISPLAY_PORT=5002` before starting `claude`). The server and every script that
talks to it (`send.py`, `push_stats.py`, `autorun_wait.py`, `dice_player.py`, `wrapper.py`)
read the same variable, so they always agree. A value that is not a port number stops them
with an error instead of falling back to 5001.

To run a second display beside one that is already running (another campaign, or a test
display next to a game), don't use `start-display.sh`: it stops every running display
first. Start the app directly with its own port and runtime directory, and run its scripts
with the same two variables. Use the same scheme for both (HTTP, or both `--tls`), because
the `.scheme` marker lives in this directory.

```bash
DND_DISPLAY_PORT=5002 DND_RUNTIME_DIR=/tmp/dnd-display-2 \
  python3 ${CLAUDE_SKILL_DIR}/display/dnd-display-app.py
```

### 3. Open the browser tab

```
# 5001 is the default port (see DND_DISPLAY_PORT above)
http://localhost:5001
# or from another device (LAN mode):
http://<your-machine-ip>:5001
# with --tls:
https://<your-machine-ip>:5001
```

**To display on a TV or other device:**
- **Cast tab** — Chrome → three-dot menu → Cast → Cast tab → select your Chromecast or smart TV
- **Screen mirror** — macOS Control Centre → Screen Mirroring → Apple TV / AirPlay receiver
- **iPad / tablet** — start with `--lan`, open `http://<your-ip>:5001` in Safari or Chrome
- **Second monitor** — drag the browser window to the second display

### 4. Start your Claude session

Run `claude` directly in your terminal — no wrapper needed. The DM skill sends each narration
block, dice result, and stat update to the display via `send.py` calls automatically.

To load a campaign with the display already running:

```
/dnd load <campaign-name>
```

The skill will detect the running display and push party stats, world time, and factions
to the sidebar on load.

---

## How it works

| Component | Role |
|---|---|
| `dnd-display-app.py` | Flask server — receives `send.py` POSTs, strips ANSI codes and pure CLI rows (box borders, spinner and prompt lines, cost bars, the model/plan banner), detects scene from keywords, pushes via SSE |
| `autorun_wait.py` | Blocking wait for autorun mode — pure-python (TCC-safe), drives the turn loop between responses. One wait per display: a newer wait replaces the older one, which prints `[autorun] superseded by another DM loop` to stderr and exits 3 (for scripts; the DM's loop in SKILL.md goes by the line) |
| `send.py` | Single pipeline for all display updates — narration, dice, NPC dialogue, stat changes, timed effects |
| `push_stats.py` | Bulk stat pushes (party load, turn order, world time, factions); `--remove-player NAME` drops one card and leaves the others |
| `check_input.py` | Drains the player input queue (autorun mode) — called at turn start |
| `narration_loop.py` | Finds 7-word phrases repeated in two of the DM's last three replies (from `text_log.json`); `check_input.py` and `autorun_wait.py` quote them to the DM as a `[[...]]` directive |
| `dm_help.py` | One-shot hint fired by the ◈ DM Help button on the display |
| `audio.py` | Scans narration for SFX triggers; serves synthesized WAV files to browsers |
| `index.html` | Typewriter rendering, sky canvas, particle system, CSS gradient crossfades |

### Scene detection

The Flask server scans each text chunk for keywords and derives a scene:

| Scene | Keywords (sample) | Particles |
|---|---|---|
| Tavern / Inn | tavern, inn, hearth, ale, candle | Embers |
| Mine | mine, seam, shaft, ore | Dust |
| Forest | forest, wood, tree, hollow wood | Leaves |
| Dungeon | dungeon, corridor, torch | Dust |
| Temple | temple, shrine, altar, lantern | Smoke |
| Crypt | crypt, tomb, bones, undead | Smoke |
| Night | night, midnight, moon, star | Stars |
| Arcane | arcane, spell, rune, sigil | Sparks |
| Mountain | mountain, snow, blizzard | Snow |
| Ocean / Docks | ocean, sea, ship, wave, dock | Ripples |
| Desert | desert, sand, dune | Sand |
| City / Town | city, street, market | Rain |
| Cave | cave, grotto, stalactite | Mist |
| Swamp | swamp, bog, marsh | Mist |

Background gradient and particle type transition smoothly over ~2.5 seconds when the scene changes.

### Dynamic sky canvas

A canvas layer above the scene background renders a live sky driven by `world_time` data:

- **Time of day** — sun arcs from dawn through midday to dusk; crescent moon + twinkling stars at night; orange horizon at twilight
- **Weather** — calm (sparse clouds) → overcast → rainy → stormy (near-black); all affect cloud density, color, and opacity
- **Clouds** — 5 cloud objects drifting left, each rendered as 8 overlapping circles; wrap to opposite edge

Push world_time updates via `push_stats.py`:

```bash
python3 push_stats.py --world-time \
  '{"date":"19 Ashveil 1312 AR","day_name":"Moonday","time":"morning","season":"Long Hollow","weather":"calm"}'
```

Valid `time`: `dawn`, `morning`, `midday`, `afternoon`, `evening`, `dusk`, `night`.
A descriptive time works too (`"dawn, ~6am"`, `"early evening"`): the clock's icon follows its
first word that names a time of day.
Valid `weather`: `calm`, `clear`, `overcast`, `rainy`, `stormy`

### Stat sidebar

The right sidebar tracks each party member in real time:

- **HP bar** — current / max, temp HP shown separately
- **XP bar** — progress to next level
- **AC** — armour class
- **Spell slots** — filled pips per level; drain on use, refill on restore
- **Conditions** — coloured pills (red = danger, amber = warn, blue = info, green = buff)
- **Concentration** — purple italic label when active
- **Timed effects** — green pills with live duration: `⧗ Web · 7 rnd` (rounds), `⧗ Disguise Self 1:45` (live countdown), `⧗ Hunter's Mark ∞` (indefinite)
- **Combat turn order** — initiative tracker with current actor highlighted
- **Factions** — one card per faction: the name, and its standing (Allied → Hostile) as a coloured badge and left rule; a note shows under the name
- **Quests** — one card per quest, the whole name wrapped, its status as a badge and an optional `note` (the next step) under it. Threats come first, then active quests, then any other status; resolved and failed quests fold under **Resolved (n)**, which stays open across updates once opened

Click any character's name to open the **full character sheet modal**: attacks, spells, features, inventory, with SRD lookup links on every spell, feature and item name.

### Timed effects

Effects are started and ended via `send.py` flags, bundled with narration:

```bash
# Start a round-based concentration spell
python3 send.py --effect-start "Aldric:Web:10r:conc" --stat-slot-use "Aldric:2" << 'DNDEND'
Aldric raises his hand and a thick curtain of webbing erupts across the corridor...
DNDEND

# Start a time-based effect (minutes — live countdown in sidebar)
python3 send.py --effect-start "Mira:Disguise Self:1h" << 'DNDEND'
Mira's features shift and blur, settling into an unfamiliar face.
DNDEND

# Narrative end (broken, dispelled, dropped)
python3 send.py --effect-end "Aldric:Web" << 'DNDEND'
The webs shred and fall as Aldric's concentration shatters under the blow.
DNDEND
```

**Duration formats:** `10r` (rounds, decremented server-side on turn advance), `60m` / `8h` (live browser countdown, auto-expires), `indef` (indefinite, cleared by `--effect-end` only).

Append `:conc` to mark as concentration — sets the concentration field and clears any previous concentration spell.

When a round-based effect expires naturally (reaches 0 on turn advance), the display shows an amber expiry block in the feed. Time-based effects expire when the browser countdown hits zero and call `POST /effects/expire` automatically; the first page to call it makes the block. The block is kept in the replay log, so it survives a reconnect, but not in the session tail, so `/dnd load` does not bring it back.

**Headless fallback:** if the display is not running, use `tracker.py effect start/end/tick` — effects persist in `tracker.json` and expiry warnings print to terminal.

**What the scripts post:** `tracker.py` posts nothing to the feed (effects get there through the `send.py` flags above), only the condition list to the sidebar. `calendar.py` posts the new date (`📅 …`) after `advance`, `rest`, `set` and `time`; if the display is down or doesn't answer within 3 seconds, the command carries on without it.

### Player input panel (autorun mode)

When autorun is enabled, a collapsible input panel appears at the bottom of the display. Players on any device can submit their action before their turn with a **one-tap send** (no separate stage/ready step), and a status strip tracks the turn — *Your move → Sending… → Sent → ✓ The DM has your move → narrating*. The `✓ The DM has your move` toast fires when the autorun wait (`autorun_wait.py`) actually takes the action off the queue (POST `/queue/consumed`), not just when it's staged. A pie-clock countdown shows the remaining wait window; the queued action is picked up automatically by `check_input.py` at turn start. A roll made on the phone's dice pad reaches the DM as `[<Char>] (roll): …`. With **Send with my next message** ticked under the Roll button (the default; remembered per browser), the phone keeps the roll as a chip above the Move box (the newest five, kept across a reload of that tab; the chip's × drops one) and sends it in that player's next move request (`/player-input/stage` with `rolls`), so the rolls reach the queue together with the action, rolls first. The phone sends a held roll as its log id (the `id` in the `/player-input/dice` answer), not its text, and the display writes the line from its own log, so a number typed on a phone can't reach the DM labelled as a roll. It takes only rolls it made with `hold` under the move's character (in any case; any party member's for **Everybody**, where the Move box starts) that the DM hasn't had yet, five at most. A roll held under another name goes back to the phone (`200` with `rolls`) for that name's move; any other id is dropped. A roll goes once, so a move the phone sends again doesn't repeat it, and the log on disk keeps that across a display restart. While the move waits for other players, a newer move or a skip in its place keeps its rolls, and withdrawing it (`/player-input/unstage`) from the phone that sent it hands them back (`{"id", "text"}`) as chips. Unticked, a roll goes to the queue at once (`/player-input/dice` without `hold`, at most 30 a minute per device) and, under autorun, wakes the wait like a move. A roll that answers a DM's `--dice-request` always goes at once; one for a named request isn't queued, since the request already waits for it. Rolls don't appear in the *Queued* banner. Like a typed action, a roll sent at once is queued only for a party member (its name matched in any case; none before the party is pushed) and, with `DND_REQUIRE_APPROVAL=1`, from an approved device, and its label is cleaned like an action's text, wherever the roll shows: a label like `Stealth (DEX)` reads `Stealth DEX` on the feed too. The queue is appended to, so lines that arrive before the DM drains it are all kept; the PTY wrapper keeps the newest contiguous run that fits its caps.

Device approval defaults to trusting any LAN device; set `DND_REQUIRE_APPROVAL=1` to restore the approve/deny gate.

Enable autorun:
```
/dnd autorun on
```

**Player Settings (phone):** each device has a Settings view with a **Text Size** stepper (per-browser font scaling, anti-FOUC), a **Narration** length slider (250–2500 words → `POST /narration-pref`, surfaced to the DM as a `[[Narration length…]]` directive), and — when the device is bound to a PC — a **Rolls** toggle that flips that character between players-roll and DM-auto-roll (`POST /roll-pref`, surfaced as a `[[<Char> roll mode: …]]` directive). See the main README's [Dice & Roll Handling](../../../README.md#dice--roll-handling).

**Sheet tab (phone):** a phone bound to a character (`?char=<Name>`, matched to the pushed party in any case) shows the sheet the modal shows, with SRD lookups at the character's level on every spell, feature and item, and under it that character's file (`GET /character/<name>`); either one alone shows when the other is missing. The pushed sheet is redrawn on each stats push while the tab is open; the file is read when the tab opens. A push that leaves neither (the character left the party, say) clears the tab, which then tells the player their sheet isn't on the display right now. The tab leaves out the modal's notices for the DM (*Full sheet not loaded…*), and its colours are set for the phone's panel in each skin and theme. The shared screen never shows the file: its modal is the pushed sheet only. The file is formatted text: headings, bold and italic, bullet and numbered lists, `>` quotes and pipe tables. A character file kept in an [Obsidian](https://obsidian.md) vault renders cleanly too: a leading YAML frontmatter block is dropped, trailing block IDs (` ^some-id`) are hidden, and `[[wikilinks]]` show only their label, as plain dotted-underlined text, never a link (`[[target|label]]` → *label*, `[[target#Heading]]` → *Heading*, `[[folder/target]]` or `[[target#^block]]` → *target*; an embed `![[portrait.png]]` → *portrait.png*). A `|` inside a wikilink doesn't split a table cell, and a callout (`> [!note] Title`) shows as a quote headed *Title*. None of it is required: plain markdown files need no change.

**Journal tab (phone):** the same phone has a Journal tab that opens on that character's notes, `journal/<name>-notes.md` in the campaign folder (`GET /journal/notes/<name>`), found like the sheet: the name as given, then its slugs, keeping letters in any script (`journal/aldric-vane-notes.md`, `journal/zoë-hart-notes.md`). It uses the Sheet tab's markdown rules, reads the file when the tab opens and every 20 seconds while it stays open, and says *No notes yet* until the file exists. In LAN mode the route needs the token, like `/character/<name>`. In localhost mode (no token) it sends no CORS headers and answers only requests addressed to `localhost`, `127.0.0.1` or `[::1]`, so a page from another site can't read it, by CORS or by DNS rebinding; a tunnel to a localhost display gets 403 there, and should use LAN mode. It serves only fixed file names inside the campaign's `journal/` folder: never another campaign file, never a path taken from the request, never through a symlink or junction, and never a pipe or device; a file that is there but can't be read gives a 500. Every Obsidian comment (`%% … %%`, inline or across lines) is stripped before the file leaves the machine; an unclosed `%%` hides the rest of the file. Every `%%` starts or ends a hidden part, even inside code, so don't write `%%` in a journal file except to hide something. The server parses no markdown, so it may hide more than Obsidian's reading view, never less. The shared screen never shows notes, but devices aren't bound to characters, so any device that can open the display can read every character's notes.

**Journal: Events, Prices and Maps (shared screen and phones):** the shared screen has a **Journal** button (❦, beside DM Help; in the editorial rail) that opens a panel with three views, and each phone shows the same three beside its notes on the Journal tab (Notes · Events · Prices · Maps):
- **Events**: `journal/events.md` (`GET /journal/events`), one list item per line, opening at the newest line and following new ones while the reader is at the end. The DM appends new events at each continuity micro-save (a scene boundary, or every several turns) and at `/dm:dnd save`, so they arrive a few at a time, not every turn.
- **Prices**: `journal/prices.md` (`GET /journal/prices`), rendered like the notes.
- **Maps**: the images (SVG, PNG, JPEG, WebP) under the campaign's `maps/` folder. `GET /journal/maps` lists them as JSON (`path` relative to `maps/`, `name`, `mtime`); the view shows loose images first, then one collapsible group per folder, nested, in natural order (*Act 2* before *Act 10*), and a tap opens a map in a zoomable viewer (Esc or ✕ closes it). `GET /journal/map/<path>` serves only a path the list could hold (image names under `maps/`, no dot names, no `..`), read down from `maps/` without following a link, so an image costs one file read and not a walk of the tree; it answers with `X-Content-Type-Options: nosniff` and a `Content-Security-Policy` that blocks scripts and outside requests and sandboxes the image, since an SVG opened on its own is a document, and with `Cross-Origin-Resource-Policy: same-origin`, so another site's page can't load a map to learn which names exist. Links (symlinks, Windows junctions), anything resolving outside `maps/`, dotfiles and other file types are never listed, and neither is anything elsewhere in the campaign folder, so hidden maps live in `dm/`. The page fetches each image with the token and shows it from a `data:` URL: an `<img>` runs no SVG script, and if a map is opened on its own (*Open image in new tab*, a long press on a phone), a `data:` URL has an origin of its own, so an SVG's script there runs as any other site would, never as the display (as it would from a `blob:` URL), and can't touch the display's storage. The whole map file reaches the players, byte for byte: an SVG's comments, hidden layers (`display:none`), `<desc>` and `<metadata>` included, and `%% … %%` is not stripped from maps, so a DM version with secrets belongs in `dm/`. Map file and folder names are shown too, so a spoiler never goes in a path: `maps/Act 2/cave.svg`, not `maps/Act 2/cave-where-the-mayor-hides-the-cult.svg`.

Events and Prices go through the notes' reader: fixed names in `journal/` only, no links, `%% … %%` stripped. The open view is read again every 20 seconds, and a read that brings nothing new leaves the page alone. All four routes are gated like the notes route: the token in LAN mode; in localhost mode, no CORS headers and only requests addressed to this machine. A map that is there but can't be read answers 500, never another file.

### DM Help button

The ◈ button in the top-right corner fires a one-shot hint from `dm_help.py` — a single `--tutor` block appears in the feed with a tactical suggestion for the current situation. This is separate from tutor mode (`/dnd tutor on`) which appends hints to every response.

### Game log

With `game_log: on` in the campaign's `state.md → ## Session Flags` (`/dm:dnd game-log on`, or *Keep a log* at `/dm:dnd new`; off by default), the display writes the narration, rolls and players' moves to `<campaign>/transcripts/session-<N>.md`, N being the `Session count` in the `state.md` header (a header without one counts as 0). Each session gets its own file, so there is nothing to rename at the end, and `transcripts/` is created when the first line is written. The display reads the flag at each line, so turning it on or off mid-session needs no restart.

- A new file starts with `# Game log — <campaign>, session <N>`. Each entry is a `**[YYYY-MM-DD HH:MM:SS] Speaker:**` line (local time), then the text as the display showed it (narration after the display's own clean-up), quoted (`> `) line by line, so nothing in it can pass for another entry; the speaker is cut to one line of plain text.
- The speakers: `Narration`; an NPC's name (`send.py --npc`); `DM (roll)` (`send.py --dice`); `<Char>` for a player's move, logged when it goes to the DM, as the DM gets it, so a move edited or withdrawn before then is logged only as sent; `<Char> (roll)` for a roll on the phone's dice pad, in the display's words, logged once: when rolled, or, for one held for the next move, just before that move as it goes to the DM. The log has only rolls that reach the DM; one the device or rate checks refuse, or a held one the phone drops, still shows on the feed.
- `<Char> (DM's echo)` for the DM's version of a move (`send.py --player` / `--action`), every time; for a move typed at the terminal it is the only record. A move sent from a phone therefore has two entries, the player's words and then the DM's: both appear, as the display showed them, and nothing is skipped, so nothing is lost.
- Not logged: a line sent with `--replay` (the session tail `/dm:dnd load` puts back on the screen, logged when it was first said), tutor hints, and Inspiration, XP and milestone awards.
- Pieces from the same speaker within 2 seconds of each other are one entry: `send.py` posts a long narration as several pieces.
- A line that can't be written never breaks play: it still shows on every screen, and the display's own log says `[game-log] could not write …`. A `state.md` read that fails, comes back empty or shorter than the file (a rewrite in progress) is tried once more; if it fails again the line isn't logged and the display's log says `[game-log] could not read …`. A missing `state.md`, or one without `## Session Flags`, means no log. The flag is parsed again only when `state.md` changes, so most lines cost one `stat`. A `.campaign` name that leads outside `campaigns/` (a path separator, `..` or a drive) gets no log. With no active campaign (`push_stats.py --set-campaign ""`, sent by `/dm:dnd new` at step 1) nothing is logged or added to a session tail.

The log holds everything the players type on their phones, word for word, which is why it is off until a table turns it on. It stays in the campaign folder on the machine running the display, and it is never served: no display route reads `transcripts/`. The DM never loads a transcript; it searches one when the exact words matter (SKILL.md → *re-read the source*).

### Sound effects

`audio.py` scans narration text server-side via compiled regex patterns. On a match it broadcasts `{"sfx": name}` to all connected browsers via SSE. The browser fetches the WAV file from `/audio/sfx/<name>` (synthesized on demand, cached after first request) and plays it via Web Audio API.

**12 effect types:** impact · sword · arrow · shout · thud · magic · coins · door · low_hum · fire · breath

Requires `numpy`. If numpy is not installed the module degrades silently — WAV endpoints return 404 and the Sound Effects toggle in the browser has no effect.

The Sound Effects toggle in the top-right corner of the display enables/disables SFX. The first click also satisfies the browser's autoplay policy for Web Audio.

### Text rendering

- DM output is sent chunk by chunk via `send.py` after each narration block
- ANSI escape codes and rows that are CLI chrome (borders, cost bars, spinner and prompt lines) are stripped server-side. A model/plan banner row is dropped only when it leads with a model: a full model id (`claude-opus-4-1-20250805`), `Claude Code v2.0.14`, a model with a point version (`Sonnet 4.5`), or a model followed by its plan after a `·`, `•`, `|` or `│` separator (`Opus 4 · Claude Max`). A sentence that merely contains *professional*, *sonnet* or a model name is narration and is kept, and so is a list row such as `Professional · 2 gp/day`
- Characters render one at a time at ~36 ms per character by default (typewriter effect); the **Type Speed** row in Settings
  cycles Normal / Fast / Instant, and each browser remembers its choice across reloads (`localStorage["dnd-type-speed"]`). A hidden tab renders the text at once.
- Gaps of >1.8 seconds between chunks start a new text block
- A block is finished (its badge and play button added) 1.8 seconds after its last character is typed, or as soon as an NPC, player or dice block follows it, so the newest block never waits for the next message
- All previous responses remain visible and scroll naturally
- On a phone (`?char=<Name>` or `?view=input`) the feed sits on the **Move** tab above the action box and types at
  72 ms per character, half the desktop default, whatever Type Speed the browser has saved on the full display. Roll
  and Sheet hide it; back on Move it opens at the newest line, or where the player was if they had scrolled back
- NPC dialogue renders with an amber border; dice results render in gold inline style; tutor hints render as collapsible parchment blocks

### Desktop (TV) layout

On the full display the narration is a column of reading width, centred between the party
sidebar and the corner column, under the scene title:

- The column is 27em wide, about 60–65 characters a line, in every skin. It grows with the
  **Text Size** control; the party sidebar takes the width the column leaves (210–300px).
- The corner column stacks the world clock, the **Phone** button and the settings, spaced from
  their measured heights. In the editorial skin the column clears the clock and the launcher rail.
- The world clock shows `world_time.time` on its own line under the date. A long `date`, `time`
  or `season` wraps inside the clock instead of widening it over the narration.
- From 1100px wide, the sidebar, clock and settings text is 1.5× its base size.
- The phone view (`?view=input`, `?char=`) is unchanged.

---

## Troubleshooting

**Nothing appears on screen**
- Confirm Flask is running: `curl -s http://localhost:5001/ping` should return `ok` (use `https://` if started with `--tls`)
- Confirm you're running the DM skill (`/dnd load`) rather than bare `claude`
- If the display runs on another port, `DND_DISPLAY_PORT` must be set where Claude Code runs too, or `send.py` posts to 5001
- Check the browser console for SSE connection errors

**Phone stops receiving new narration after the screen locked**
- The page reopens the stream by itself when it becomes visible after more than 10 seconds hidden, when it is restored from the back/forward cache, and when the network comes back; the replay then rebuilds the feed, and with Auto Narrate on the page reads the narration it missed, oldest first: at most the 5 newest blocks, and only those logged in the last 10 minutes (each block is a paid TTS call); older missed blocks stay on screen, unread
- Reload the page only if new lines still don't arrive

**Display won't start: the port is taken**
- `app.log` shows `Address already in use`: another program holds 5001. Set `DND_DISPLAY_PORT` to a free port (see *Port* under Setup)

**Autorun says `[autorun] superseded by another DM loop`**
- A newer `autorun_wait.py` took over the display, and the players' actions now go to it.
- From the wait the DM started most recently, it means a second DM session is attached to this display. Close one: two sessions that keep restarting their waits take turns taking player messages. Leave `autorun` in `state.md` alone, since both sessions read it; if the session you keep is the one whose wait stopped, ask its DM to restart the wait.
- From an older wait of the same session (one moved to the background, or left running after an interrupt), it only means the DM's newer wait replaced it: nothing to do.

**Browser shows certificate warning**
- Only expected when started with `--tls`. Click "Advanced → Proceed" once; the browser will remember it.
- In HTTP mode (default) there are no certificate warnings.

**Scene never changes**
- Scene detection requires keywords in the DM narration
- The buffer window is 20 chunks — it may take a few paragraphs to trigger

**Timed effect pills not appearing**
- Confirm `--effect-start` was sent in the `send.py` call that delivered the narration
- Check `stats.json` in the display directory — effects should appear under the player's `effects` array
- If the 2-minute Disguise Self pill isn't counting down, check that `started_at` is a Unix timestamp (not zero)

**Sound effects not playing**
- Click the Sound Effects toggle once to enable; this also unlocks the Web Audio context
- Confirm numpy is installed: `python3 -c "import numpy; print(numpy.__version__)"`
- Check browser console for fetch errors to `/audio/sfx/<name>`

**Particles are slow / choppy**
- Reduce particle count in `index.html` → `PARTICLE_COUNT` object
- Mist and ripples use canvas ellipses; leaves use `save()/restore()` — reduce these first

**LAN mode — browsers on other devices can't connect**
- Confirm the server started with `--lan` (look for `LAN mode (0.0.0.0:5001)` in output)
- Check your machine's firewall allows port 5001 (or your `DND_DISPLAY_PORT`) inbound TCP

**TLS cert install — iOS**
- In Safari, open `http://<your-ip>:8080/cert.pem` → tap Allow to download
- Go to Settings → General → VPN & Device Management → install the downloaded profile
- Go to Settings → General → About → Certificate Trust Settings → enable full trust for the cert

---

## Quick reference

```bash
DISPLAY=${CLAUDE_SKILL_DIR}/display

# Start the display (force-kills any previous instance)
bash $DISPLAY/start-display.sh
# or for LAN access (HTTP, no cert required):
bash $DISPLAY/start-display.sh --lan
# or for LAN with TLS (public/untrusted networks):
bash $DISPLAY/start-display.sh --lan --tls

# Open the display BEFORE starting your session
open http://localhost:5001   # same machine
# or: open http://<your-ip>:5001  (LAN device)
# with --tls: open https://<your-ip>:5001

# Start a session — no wrapper needed
claude   # then: /dnd load <campaign>

# Send narration manually
python3 $DISPLAY/send.py << 'DNDEND'
The door groans open onto darkness.
DNDEND

# Send with stat changes bundled
python3 $DISPLAY/send.py --stat-hp "Mira:8:17" --stat-condition-add "Mira:Poisoned" << 'DNDEND'
The dart catches Mira in the neck. She staggers.
DNDEND

# Start a timed effect
python3 $DISPLAY/send.py --effect-start "Mira:Bless:10r:conc" << 'DNDEND'
Mira's prayer takes hold — a faint golden shimmer surrounds the party.
DNDEND
```
