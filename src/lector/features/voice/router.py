"""The contextual voice command router (Milestone 8.4).

`docs/ARCHITECTURE.md`'s "Voice context router" section frames the shape:
the recognizer has always run one active grammar at a time — `wake.py`
proves the pattern by swapping between the idle wake grammar and the full
command grammar — and this module generalizes that from two grammars to one
per screen or dialog. A **context** is whichever screen or dialog currently
has the reader's attention (`HOME`, `READING`, `SETTINGS`, and the
dialog/picker/dictation contexts Milestones 8.6-8.8 add); the active grammar
is always the fixed **global** command set — available no matter what is on
screen — unioned with that context's own scoped set.

Two things are deliberately kept apart:

* **`command_grammar.py` still owns the reading grammar entirely** — its
  navigation/highlight phrasings, its numeric `GOTO_PAGE` parsing, its
  highlight-trigger parsing, and Milestone 8.3's near-miss clarification are
  all untouched by this module. Migrating the reading grammar into the
  `READING` context means routing to it, not rewriting it: `resolve()` below
  delegates to `command_grammar.resolve()` unchanged whenever `READING` is
  active, which is what keeps this migration behavior-preserving rather than
  a rewrite in disguise.

* **Global commands are matched before a context is consulted at all**, via
  their own small fixed-phrase table (`GLOBAL_PHRASES`) and the same
  `fuzzy.best_match` primitive `command_grammar` uses. `docs/TASKS.md` names
  the set this milestone builds: "undo"/"redo" (wired to the existing
  `undo_highlight`/`redo_highlight`), "help"/"what can I say", and "go home".
  "close app"/"quit" (Milestone 8.11) joins the set once Milestone 8.1's close
  gatekeeper exists for it to invoke — `Api.close_app()` calls
  `window.destroy()`, the exact same call `handle_window_closing()` itself
  makes to reissue a confirmed close, so the dirty-document check and
  save-or-discard prompt 8.1 built run unchanged; no separate close logic was
  added here. Global matching is confident-only: unlike
  `command_grammar.resolve`, there is no near-miss clarification tier for
  these, for the same reason 8.3 excluded `GOTO_PAGE` and the highlight
  triggers from its own — "did you mean 'go home'?" is a fair question only
  once there is a real ambiguity to have observed in practice, and these are
  short, low-collision phrases where guessing at one has not been shown to
  help.

`READING`'s scoped set is migrated from `command_grammar`, unchanged.
`HOME` and `SETTINGS` gain their own fixed-phrase tables here in Milestone
8.5 — `HOME_PHRASES`/`SETTINGS_PHRASES`, matched the same way
`GLOBAL_PHRASES` is (a single `fuzzy.best_match` against that context's own
ordered phrase list, confident-only — no near-miss tier, for the same
"not enough observed ambiguity to justify guessing" reason global commands
have none). Each intent calls the exact function its equivalent click
handler already calls (`home.js`/`settings.js`), so voice never grows a
second copy of what a click does. `OPEN_DIALOG`/`SAVE_DIALOG` gain theirs in
Milestone 8.7, once the native OS file choosers they replace are gone —
`DIALOG_PICK` reads a spoken row number the same way `PICKER`'s numbers do
(reusing 8.6's number-parsing mechanic), plus `DIALOG_UP`/`CANCEL` and, for
`SAVE_DIALOG` only, `DIALOG_CONFIRM`. Until a context has one, it hears
nothing but the global commands — a screen with no voice commands of its own
must not still be listening for a different screen's grammar, which is the
accidental behavior this router replaces (before it, every recognizer was
built from the reading grammar regardless of which screen was open, because
there was only ever one grammar to reach for).

`DICTATION` (Milestone 8.8) is the one exception to "global commands are
matched before a context is consulted at all": while it is active, `resolve`
skips global matching entirely and tries only `DICTATION_PHRASES` ("done" to
confirm, "cancel"/"never mind" to abandon), falling through to
`{"command": None, ...}` for anything else. Every other context needs global
commands to win first so a misheard "undo" is not swallowed by a context
grammar that happens to share a word; `DICTATION` needs the opposite,
because its "anything else" is not silence but arbitrary dictated text a
reader is actively speaking, via open-vocabulary recognition
(`VoiceEngine.set_vocabulary(None)`, reached through
`Api._refresh_voice_vocabulary`'s own special case for this context). A
dictated sentence that happens to contain "help" or "go home" must reach the
caller as plain text, not get hijacked into a global command partway through
being spoken.
"""
import functools

from lector.features.voice import command_grammar, fuzzy

HOME = "home"
READING = "reading"
SETTINGS = "settings"
SAVE_DIALOG = "save_dialog"
OPEN_DIALOG = "open_dialog"
PICKER = "picker"
DICTATION = "dictation"
# Milestone 8.9: the Remove-from-Recent confirmation dialog's own context —
# deliberately not folded into `SAVE_DIALOG`/`OPEN_DIALOG` despite the shared
# `.dialog-scrim` chrome, since this dialog's intents (confirm/cancel a
# removal) have nothing to do with either file dialog's row-picking grammar.
REMOVE_CONFIRM = "remove_confirm"
# Milestone 8.9: the "Save changes?" confirmation's own context — distinct
# from `SAVE_DIALOG` above, which belongs to the Save-As folder browser
# (Milestone 8.7) and already owns that name; this is the separate, older
# copy/overwrite/discard/cancel prompt reading-save.js's `promptSaveIfDirty` opens.
SAVE_CONFIRM = "save_confirm"
# Milestone 8.12: the "What can I say?" panel as a modal scope. It used to leave
# the screen beneath it listening, so "next page" kept turning pages behind an
# open help panel; now the panel swaps to its own tiny grammar on open and the
# previous screen's grammar is restored on close (`Api.push_voice_context`/
# `pop_voice_context`).
REFERENCE = "reference"
# Milestone 8.12: Settings' spoken confirmation for "overwrite the original".
OVERWRITE_CONFIRM = "overwrite_confirm"
# Hardening H2: "Save a copy" onto a file that already exists asks first.
REPLACE_CONFIRM = "replace_confirm"
# Hardening H5: the password box for a password-protected PDF. A password is
# typed, never spoken: dictating one would put it in a transcript.
PASSWORD_PROMPT = "password_prompt"
# Milestone F1: a file tool's dialog (Compress, Make searchable, Export as
# images, Convert to PDF, choosing a PDF) and the close gatekeeper's "Stop it
# and close?" while a file job runs.
FILE_TOOL = "file_tool"
# Milestone F2: Organise pages, while its grid replaces the reader. Not modal:
# the globals ("undo", "what can I say", "go home") still reach the page, which
# decides what they mean there.
ORGANISE = "organise"
# Organise's Insert pages dialog: the file tools' answers plus its four places
# by name. Its own scope so the other file tools don't hear the places.
ORGANISE_INSERT = "organise_insert"

# Every context a page or dialog may declare itself as, via `Api.set_voice_context`.
# Extendable: 8.6-8.9 add screens that need no new entry here beyond what is
# already listed, since `docs/ARCHITECTURE.md` names the full set up front.
CONTEXTS: tuple[str, ...] = (
    HOME, READING, SETTINGS, SAVE_DIALOG, OPEN_DIALOG, PICKER, DICTATION,
    REMOVE_CONFIRM, SAVE_CONFIRM, REFERENCE, OVERWRITE_CONFIRM, REPLACE_CONFIRM,
    PASSWORD_PROMPT, FILE_TOOL, ORGANISE, ORGANISE_INSERT,
)

# What a fresh `VoiceEngine`/`Api` should behave as before any page has made
# its own `set_voice_context` call — which includes every test and script
# that talks to `Api` without a frontend attached. `READING` rather than
# `HOME` on purpose: before this router existed, every screen got the full
# reading grammar because there was only one, so defaulting here to anything
# narrower would silently change what a caller who has not opted into
# contexts yet can say, which is exactly the "without changing its behavior"
# migration this milestone promises. `home.js` and (from Milestone 8.5)
# `settings.js` narrow themselves explicitly on load; nothing needs to narrow
# by default.
DEFAULT_CONTEXT = READING

# Intent names, exactly like `command_grammar`'s: they cross the bridge to JS
# as plain strings and are part of the frontend contract.
UNDO = "UNDO"
REDO = "REDO"
HELP = "HELP"
GO_HOME = "GO_HOME"
# Milestone 8.8: the one way into dictation mode, reachable from wherever the
# "What can I say?" panel's search field can be reached (today, only reading,
# via HELP) — a global command rather than a `READING`-scoped one so it does
# not need duplicating into `command_grammar.py`, which `READING` delegates
# to unchanged. It is a silent no-op anywhere the panel is not wired to open,
# the same way `HELP` already is on Home (docs/TASKS.md's build order has not
# reached wiring Home's own reference panel yet).
START_DICTATION = "START_DICTATION"
# Milestone 8.11: the last global command `docs/TASKS.md` names for this
# milestone range. Deliberately held until now because it needed Milestone
# 8.1's close gatekeeper (`Api.handle_window_closing`) to invoke — see
# `Api.close_app()`.
CLOSE_APP = "CLOSE_APP"
# Milestone 8.12: the navigation commands every screen shares. Each screen
# decides what the intent *does* there (Home opens its dialog, Settings
# navigates to Home first, Reading asks about unsaved highlights first), the
# same split `HELP` and `GO_HOME` already use.
OPEN_PDF = "OPEN_PDF"
OPEN_SETTINGS = "OPEN_SETTINGS"
GO_RECENT = "GO_RECENT"

# Phrasings per global intent — the exact wording `docs/TASKS.md` and
# `docs/ARCHITECTURE.md` name for 8.4 (and, for CLOSE_APP, 8.11). Unlike
# `command_grammar.PHRASES`, these are deliberately single-phrase where the
# docs only ever name one wording — except CLOSE_APP, whose two wordings
# ("close app"/"quit") are both named explicitly in `docs/TASKS.md`'s 8.11
# entry: adding synonyms nobody asked for is scope the docs did not
# authorize, the same restraint `command_grammar.HIGHLIGHT_TRIGGERS` already
# applies to its own single trigger.
GLOBAL_PHRASES: dict[str, tuple[str, ...]] = {
    UNDO: ("undo",),
    REDO: ("redo",),
    HELP: ("what can i say", "help"),
    GO_HOME: ("go home",),
    START_DICTATION: ("start search",),
    CLOSE_APP: ("close app", "quit"),
    OPEN_PDF: ("open a pdf", "open pdf"),
    OPEN_SETTINGS: ("open settings",),
    GO_RECENT: ("go to recent", "show recent files"),
}

# Home context (Milestone 8.5): opening a PDF from Recent. (`OPEN_SETTINGS`
# started here and became global in Milestone 8.12.) "Which specific card" has no natural spoken label and is 8.6's
# numbered-overlay picker to solve (see docs/ARCHITECTURE.md); "the most
# recent one" does have one — "recent" already means "most recent" in
# `docs/PRD.md`'s own Recent-list language — so only that single card is
# reachable by voice until 8.6 lands.
OPEN_RECENT = "OPEN_RECENT"

HOME_PHRASES: dict[str, tuple[str, ...]] = {
    OPEN_RECENT: ("open recent", "resume reading"),
}

# Milestone 8.9: removing a Recent entry by voice. Mirrors OPEN_RECENT/
# OPEN_PICKER's own split exactly — "remove recent" acts on the single most-
# recent card, the one with a natural spoken label, while "remove a file"
# puts the numbered-overlay picker (below) into a removal mode for any other
# card. Neither ever removes anything directly: both route through the same
# `removeEntry()`/confirmation-dialog flow the icon-button click uses
# (docs/DESIGN_SYSTEM.md — voice never skips that confirmation).
REMOVE_RECENT = "REMOVE_RECENT"
REMOVE_PICKER = "REMOVE_PICKER"
HOME_PHRASES[REMOVE_RECENT] = ("remove recent", "delete recent")
HOME_PHRASES[REMOVE_PICKER] = ("remove a file", "delete a file")

# Favorites. Navigation to the Favorites list (back to Recent is the global
# `GO_RECENT` since Milestone 8.12). Two intents also exist for starring a file,
# and the same two-step split OPEN_RECENT/OPEN_PICKER and REMOVE_RECENT/
# REMOVE_PICKER already use for starring a file: "favorite recent" acts on the
# single most-recent file (the one with a natural spoken label), "favorite a
# file" puts the numbered-overlay picker into a favoriting mode for any other.
# Both toggle — starring an already-starred file un-stars it — and neither
# needs a confirmation: unlike removal, it is undone by saying it again. Phrases
# are kept clear of the existing "recent"/"a file" ones so the fuzzy matcher
# can't mistake one for another.
OPEN_FAVORITES = "OPEN_FAVORITES"
FAVORITE_RECENT = "FAVORITE_RECENT"
FAVORITE_PICKER = "FAVORITE_PICKER"
HOME_PHRASES[OPEN_FAVORITES] = ("open favorites", "show favorites")
HOME_PHRASES[FAVORITE_RECENT] = ("favorite recent", "star recent")
HOME_PHRASES[FAVORITE_PICKER] = ("favorite a file", "star a file")

# Milestone F1: Home's Tools page. Closest to "open settings" (0.54) and "open
# pdf" (0.50), under the match threshold.
OPEN_TOOLS = "OPEN_TOOLS"
HOME_PHRASES[OPEN_TOOLS] = ("open tools",)

# Milestone F2: two of the Tools page's cards, anywhere on Home. Combine files
# opens its dialog; Split asks which PDF first, as its card does. "combine
# files" is closest to "show recent files" (0.47), "split" to "quit" (0.40).
COMBINE_FILES = "COMBINE_FILES"
SPLIT_PDF = "SPLIT_PDF"
HOME_PHRASES[COMBINE_FILES] = ("combine files",)
HOME_PHRASES[SPLIT_PDF] = ("split",)

# Settings context (Milestone 8.5): theme switching and the existing
# save/reopen preference toggles, per docs/TASKS.md. Three single-phrase
# theme intents rather than one intent with a parsed "which theme" argument
# (the way GOTO_PAGE parses a number) — three fixed words don't earn a
# second parsing mechanism when `command_grammar`'s fixed-phrase pattern
# already covers it exactly.
THEME_LIGHT = "THEME_LIGHT"
THEME_DARK = "THEME_DARK"
THEME_SEPIA = "THEME_SEPIA"
SAVE_COPY = "SAVE_COPY"
SAVE_OVERWRITE = "SAVE_OVERWRITE"
REOPEN_CONTINUE = "REOPEN_CONTINUE"
REOPEN_START = "REOPEN_START"

SETTINGS_PHRASES: dict[str, tuple[str, ...]] = {
    THEME_LIGHT: ("light theme",),
    THEME_DARK: ("dark theme",),
    THEME_SEPIA: ("sepia theme",),
    SAVE_COPY: ("save a copy",),
    SAVE_OVERWRITE: ("overwrite the original",),
    REOPEN_CONTINUE: ("continue where i left off",),
    REOPEN_START: ("start at the beginning",),
}

# Home context, continued (Milestone 8.6): the way into the numbered-overlay
# picker itself. Kept in HOME_PHRASES rather than a new table, the same way
# OPEN_SETTINGS/OPEN_RECENT already live there — Home is what currently has a
# list worth picking from; a future screen with its own list gains its own
# equivalent entry rather than this being generalized ahead of a second
# caller existing.
OPEN_PICKER = "OPEN_PICKER"
HOME_PHRASES[OPEN_PICKER] = ("pick a file", "choose a file")

# Milestone 8.12: "open number N" opens the Nth row of whatever Recent or
# Favorites is showing, in on-screen order, without first asking for the
# badges. Not a fixed phrase (the number varies), so, like `GOTO_PAGE`, it is
# parsed: a lead from `OPEN_NUMBER_PREFIXES`, then a spoken number.
OPEN_NUMBER = "OPEN_NUMBER"
OPEN_NUMBER_PREFIXES: tuple[str, ...] = ("open number",)

# Picker context (Milestone 8.6): docs/ARCHITECTURE.md's "Numbered-overlay
# picker" — a list item with no natural single-word voice label (a specific
# Recent card, say) gets a numbered badge instead, and saying the number
# performs the same action a click on it would. The number itself is not a
# fixed phrase — `_parse_picker_number` below reads it as a spoken number the
# same way `command_grammar._parse_goto` does for GOTO_PAGE — so this table
# only needs the one fixed phrase that isn't a number: a way out without
# picking anything.
PICK = "PICK"
CANCEL = "CANCEL"

PICKER_PHRASES: dict[str, tuple[str, ...]] = {
    CANCEL: ("cancel", "never mind"),
}

# Every word `_parse_picker_number` can read as part of a spoken number,
# reusing `command_grammar`'s own number vocabulary (`_UNITS`/`_TENS`/
# `_HUNDRED`) rather than a second copy of it — Recent is capped at 10
# (`docs/DESIGN_SYSTEM.md`'s Miller's Law note), but nothing here hardcodes
# that cap, so a future, larger list is not silently unreachable past ten.
# Also reused as-is by `OPEN_DIALOG`/`SAVE_DIALOG` below, whose rows are
# numbered the same way and are not capped at 20 either.
_PICKER_NUMBER_WORDS: tuple[str, ...] = tuple(sorted(
    set(command_grammar._UNITS) | set(command_grammar._TENS)
    | {command_grammar._HUNDRED, command_grammar._FILLER}
))

# Open/Save-As dialog contexts (Milestone 8.7): docs/ARCHITECTURE.md's
# replacement for the native OS file choosers, which the router could not
# see or drive. Each row (a folder or a PDF file) is numbered the same way a
# Recent card is in `PICKER`, and `DIALOG_PICK` reads the spoken number the
# same way `PICK` does — the frontend decides what picking a given row does
# (open a file, navigate into a folder) since that is a property of the row,
# not something the grammar needs to know. `DIALOG_UP` and `CANCEL` are
# shared by both dialogs; `DIALOG_CONFIRM` ("save here") only makes sense for
# `SAVE_DIALOG` — there is nothing to confirm in `OPEN_DIALOG`, where picking
# a file row already opens it.
DIALOG_UP = "DIALOG_UP"
DIALOG_PICK = "DIALOG_PICK"
DIALOG_CONFIRM = "DIALOG_CONFIRM"

# Quick Access chips (Home/Desktop/Documents/Downloads) have natural spoken
# labels, so they are reached by name rather than by number — one intent per
# chip, matching the fixed-phrase-table pattern every other intent here uses.
DIALOG_HOME = "DIALOG_HOME"
DIALOG_DESKTOP = "DIALOG_DESKTOP"
DIALOG_DOCUMENTS = "DIALOG_DOCUMENTS"
DIALOG_DOWNLOADS = "DIALOG_DOWNLOADS"

_DIALOG_QUICK_ACCESS_PHRASES: dict[str, tuple[str, ...]] = {
    # Not a bare "home": these dialogs also take a bare row number, and "home"
    # was heard as "one" and picked row one. "home folder" is two words, which
    # no number phrase sounds like. Not "go home" either: that is the global
    # GO_HOME, which resolve() matches first. "go to home folder" follows the
    # other chips' "go to <name>" form without colliding with it.
    DIALOG_HOME: ("home folder", "go to home folder"),
    DIALOG_DESKTOP: ("desktop", "go to desktop"),
    DIALOG_DOCUMENTS: ("documents", "go to documents"),
    DIALOG_DOWNLOADS: ("downloads", "go to downloads"),
}

OPEN_DIALOG_PHRASES: dict[str, tuple[str, ...]] = {
    DIALOG_UP: ("go up", "up a folder", "back a folder", "parent folder"),
    CANCEL: ("cancel", "never mind"),
    **_DIALOG_QUICK_ACCESS_PHRASES,
}

SAVE_DIALOG_PHRASES: dict[str, tuple[str, ...]] = {
    DIALOG_UP: ("go up", "up a folder", "back a folder", "parent folder"),
    CANCEL: ("cancel", "never mind"),
    **_DIALOG_QUICK_ACCESS_PHRASES,
    DIALOG_CONFIRM: ("save here", "save it", "confirm save"),
}

# Dictation context (Milestone 8.8): docs/ARCHITECTURE.md's "Dictation mode"
# — the one free-text field that exists today, the command-reference panel's
# live search. `START_DICTATION` (above, global) pushes this context;
# `STOP_DICTATION` ("done") pops it back to a resting context and keeps
# whatever was dictated, the same way `CANCEL` pops it back and discards.
# Reuses `CANCEL` rather than a second exit intent — "cancel" already means
# "leave without keeping this" in `PICKER`/the file dialogs, and dictation's
# cancel means exactly the same thing. Deliberately just these two phrases:
# resolve() skips global matching while this context is active (see the
# module docstring), so anything else falls through as dictated text instead
# of being matched against a table at all.
STOP_DICTATION = "STOP_DICTATION"

DICTATION_PHRASES: dict[str, tuple[str, ...]] = {
    STOP_DICTATION: ("done",),
    CANCEL: ("cancel", "never mind"),
}

# Remove-from-Recent confirmation context (Milestone 8.9): reached from
# REMOVE_RECENT/REMOVE_PICKER above or from the icon-button click — the
# dialog is voice-drivable regardless of which way it was opened, since a
# reader who clicked the icon-button should still be able to finish the
# confirmation by voice. Reuses CANCEL rather than a second "back out"
# intent, the same way PICKER/the file dialogs already do.
CONFIRM_REMOVE = "CONFIRM_REMOVE"

REMOVE_CONFIRM_PHRASES: dict[str, tuple[str, ...]] = {
    CONFIRM_REMOVE: ("remove it", "confirm remove"),
    CANCEL: ("cancel", "never mind"),
}

# Save-changes confirmation context (Milestone 8.9): reading-save.js's
# `promptSaveIfDirty` (the "Save changes?" dialog, distinct from the
# `SAVE_DIALOG` Save-As folder browser above). Reuses SAVE_COPY/SAVE_OVERWRITE
# from SETTINGS_PHRASES rather than inventing new intent names for the same
# choice — saying either one both selects that option and confirms in a
# single command, the same one-command-does-the-whole-action mapping
# REMOVE_CONFIRM above already establishes, matching docs/TASKS.md 8.9's "no
# new dialog logic needed". DONT_SAVE is only meaningful when the dialog's
# Don't-Save button is offered (`allowDiscard`); when it isn't, save-dialog.js
# treats the phrase as a no-op, the same as the hidden button being
# unclickable by mouse.
DONT_SAVE = "DONT_SAVE"

SAVE_CONFIRM_PHRASES: dict[str, tuple[str, ...]] = {
    SAVE_COPY: ("save a copy",),
    SAVE_OVERWRITE: ("overwrite the original",),
    DONT_SAVE: ("don't save", "do not save"),
    CANCEL: ("cancel", "never mind"),
}

# "What can I say?" panel (Milestone 8.12). Reuses CANCEL, the same "leave
# without doing anything" the other modal scopes use. Deliberately no bare
# "close": it sits one misheard word from the global "close app".
REFERENCE_PHRASES: dict[str, tuple[str, ...]] = {
    CANCEL: ("got it", "go back", "cancel", "never mind"),
}

# Settings' overwrite confirmation (Milestone 8.12). The confirming phrase is
# a deliberate two-word one: a bare "yes"/"okay" is too easy to produce by
# accident for something that rewrites the reader's own PDFs.
CONFIRM_OVERWRITE = "CONFIRM_OVERWRITE"

OVERWRITE_CONFIRM_PHRASES: dict[str, tuple[str, ...]] = {
    CONFIRM_OVERWRITE: ("confirm overwrite",),
    CANCEL: ("cancel", "never mind"),
}

# The Save-a-copy "Replace <name>?" question (hardening H2). Two-word
# confirmations for the same reason as above: it overwrites a file on disk.
CONFIRM_REPLACE = "CONFIRM_REPLACE"

REPLACE_CONFIRM_PHRASES: dict[str, tuple[str, ...]] = {
    CONFIRM_REPLACE: ("confirm replace", "replace it"),
    CANCEL: ("cancel", "never mind"),
}

# Hardening H5: the password box only listens for "cancel". Opening the PDF
# takes the typed password, so there is nothing else to say.
PASSWORD_PROMPT_PHRASES: dict[str, tuple[str, ...]] = {
    CANCEL: ("cancel", "never mind"),
}

# Milestone F1: inside a file tool's dialog, "confirm" presses the primary
# button (Compress, Export 120 images, Continue, Create PDF, Done; "Stop and
# close" in the close gatekeeper's question), "cancel" closes it or stops a
# running job, and a bare number picks that option card. One word is enough
# here: nothing a tool does changes a file that is already there — it writes
# a new one, and replacing a name that is taken still asks "Replace?" first.
# Formats, resolutions and page ranges are chosen by mouse or keyboard.
TOOL_CONFIRM = "TOOL_CONFIRM"

FILE_TOOL_PHRASES: dict[str, tuple[str, ...]] = {
    TOOL_CONFIRM: ("confirm",),
    CANCEL: ("cancel", "never mind"),
}

# Organise's Insert pages: where the pages go, by name, on top of the file
# tools' grammar (a bare number still picks the place, counted from the
# left). "before the selection" and "after the selection" score 0.75 against
# each other, above the 0.72 match threshold: an exact phrase always wins, and
# a mishearing only moves the choice, which nothing applies until "confirm".
INSERT_AT_START = "INSERT_AT_START"
INSERT_BEFORE = "INSERT_BEFORE"
INSERT_AFTER = "INSERT_AFTER"
INSERT_AT_END = "INSERT_AT_END"

ORGANISE_INSERT_PHRASES: dict[str, tuple[str, ...]] = {
    **FILE_TOOL_PHRASES,
    INSERT_AT_START: ("at the start",),
    INSERT_BEFORE: ("before the selection",),
    INSERT_AFTER: ("after the selection",),
    INSERT_AT_END: ("at the end",),
}


# Milestone F2: Organise pages. "done" applies the page changes and goes back
# to reading (the Done button); "cancel" is the Cancel button, which leaves
# without applying them (asking first when there are changes). Selecting,
# turning and deleting act on the selection, as the action bar's buttons do;
# picking particular pages by voice is deliberately not offered. "delete
# pages" only opens the confirmation, where "confirm" deletes (FILE_TOOL).
# The global "undo" and "redo" are the draft's own here. Measured against
# each other and every global: the opposites are the closest ("rotate left"
# and "rotate right" 0.67, "select all" and "select none" 0.64), under the
# match threshold.
ORGANISE_DONE = "ORGANISE_DONE"
SELECT_ALL = "SELECT_ALL"
SELECT_NONE = "SELECT_NONE"
ROTATE_LEFT = "ROTATE_LEFT"
ROTATE_RIGHT = "ROTATE_RIGHT"
DELETE_PAGES = "DELETE_PAGES"

ORGANISE_PHRASES: dict[str, tuple[str, ...]] = {
    ORGANISE_DONE: ("done", "exit organise", "back to reading"),
    CANCEL: ("cancel",),
    SELECT_ALL: ("select all",),
    SELECT_NONE: ("select none",),
    ROTATE_LEFT: ("rotate left",),
    ROTATE_RIGHT: ("rotate right",),
    DELETE_PAGES: ("delete pages",),
}

# Modal scopes that do not let screen-level globals through (Milestone 8.12),
# mapped to the few they do. Every other context matches the whole global set
# first, so "open settings" or "quit" resolved behind these dialogs and was
# only inert because each page's listener happened to swallow it; a page that
# forgot would navigate or quit behind an open modal. Refusing them here makes
# "modal" a property of the router, not of three separate page guards. Also
# narrows what the recognizer listens for: a misheard word cannot become
# "quit" when "quit" is not in the grammar at all.
MODAL_ALLOWED_GLOBALS: dict[str, frozenset[str]] = {
    REFERENCE: frozenset({HELP, START_DICTATION}),
    OVERWRITE_CONFIRM: frozenset(),
    REPLACE_CONFIRM: frozenset(),
    PASSWORD_PROMPT: frozenset(),
    FILE_TOOL: frozenset(),
    ORGANISE_INSERT: frozenset(),
}


def _flatten_phrases(phrases: dict[str, tuple[str, ...]]) -> tuple[tuple[str, ...], dict[str, str]]:
    """Shared by every fixed-phrase table here (global, home, settings):
    the ordered candidate list `fuzzy.best_match` compares against, and the
    matched-phrasing → intent lookup, both built once at import since
    `resolve` runs per utterance."""
    ordered = tuple(phrasing for phrasings in phrases.values() for phrasing in phrasings)
    mapping = {
        phrasing: intent for intent, phrasings in phrases.items() for phrasing in phrasings
    }
    return ordered, mapping


_GLOBAL_ORDERED_PHRASES, _GLOBAL_PHRASE_TO_INTENT = _flatten_phrases(GLOBAL_PHRASES)
_HOME_ORDERED_PHRASES, _HOME_PHRASE_TO_INTENT = _flatten_phrases(HOME_PHRASES)
_SETTINGS_ORDERED_PHRASES, _SETTINGS_PHRASE_TO_INTENT = _flatten_phrases(SETTINGS_PHRASES)
_PICKER_ORDERED_PHRASES, _PICKER_PHRASE_TO_INTENT = _flatten_phrases(PICKER_PHRASES)
_OPEN_DIALOG_ORDERED_PHRASES, _OPEN_DIALOG_PHRASE_TO_INTENT = _flatten_phrases(OPEN_DIALOG_PHRASES)
_SAVE_DIALOG_ORDERED_PHRASES, _SAVE_DIALOG_PHRASE_TO_INTENT = _flatten_phrases(SAVE_DIALOG_PHRASES)
_DICTATION_ORDERED_PHRASES, _DICTATION_PHRASE_TO_INTENT = _flatten_phrases(DICTATION_PHRASES)
_REMOVE_CONFIRM_ORDERED_PHRASES, _REMOVE_CONFIRM_PHRASE_TO_INTENT = _flatten_phrases(REMOVE_CONFIRM_PHRASES)
_SAVE_CONFIRM_ORDERED_PHRASES, _SAVE_CONFIRM_PHRASE_TO_INTENT = _flatten_phrases(SAVE_CONFIRM_PHRASES)
_REFERENCE_ORDERED_PHRASES, _REFERENCE_PHRASE_TO_INTENT = _flatten_phrases(REFERENCE_PHRASES)
_OVERWRITE_CONFIRM_ORDERED_PHRASES, _OVERWRITE_CONFIRM_PHRASE_TO_INTENT = _flatten_phrases(
    OVERWRITE_CONFIRM_PHRASES
)
_REPLACE_CONFIRM_ORDERED_PHRASES, _REPLACE_CONFIRM_PHRASE_TO_INTENT = _flatten_phrases(
    REPLACE_CONFIRM_PHRASES
)
_PASSWORD_PROMPT_ORDERED_PHRASES, _PASSWORD_PROMPT_PHRASE_TO_INTENT = _flatten_phrases(
    PASSWORD_PROMPT_PHRASES
)
_FILE_TOOL_ORDERED_PHRASES, _FILE_TOOL_PHRASE_TO_INTENT = _flatten_phrases(FILE_TOOL_PHRASES)
_ORGANISE_INSERT_ORDERED_PHRASES, _ORGANISE_INSERT_PHRASE_TO_INTENT = _flatten_phrases(
    ORGANISE_INSERT_PHRASES
)
_ORGANISE_ORDERED_PHRASES, _ORGANISE_PHRASE_TO_INTENT = _flatten_phrases(ORGANISE_PHRASES)

# Per-context lookup for `resolve`'s fixed-phrase contexts — every context
# except `READING` (which delegates to `command_grammar` instead) and
# `DICTATION` (handled by its own dedicated branch at the top of `resolve`,
# since unlike every other context it must *not* fall back to this table
# after failing to match — see the module docstring). `PICKER`, `OPEN_DIALOG`
# and `SAVE_DIALOG`'s tables only ever match their non-numeric phrases here —
# their row numbers are read by `_parse_picker_number`/`_parse_dialog_number`
# instead, tried first in `resolve`.
_CONTEXT_PHRASE_TABLES: dict[str, tuple[tuple[str, ...], dict[str, str]]] = {
    HOME: (_HOME_ORDERED_PHRASES, _HOME_PHRASE_TO_INTENT),
    SETTINGS: (_SETTINGS_ORDERED_PHRASES, _SETTINGS_PHRASE_TO_INTENT),
    PICKER: (_PICKER_ORDERED_PHRASES, _PICKER_PHRASE_TO_INTENT),
    OPEN_DIALOG: (_OPEN_DIALOG_ORDERED_PHRASES, _OPEN_DIALOG_PHRASE_TO_INTENT),
    SAVE_DIALOG: (_SAVE_DIALOG_ORDERED_PHRASES, _SAVE_DIALOG_PHRASE_TO_INTENT),
    REMOVE_CONFIRM: (_REMOVE_CONFIRM_ORDERED_PHRASES, _REMOVE_CONFIRM_PHRASE_TO_INTENT),
    SAVE_CONFIRM: (_SAVE_CONFIRM_ORDERED_PHRASES, _SAVE_CONFIRM_PHRASE_TO_INTENT),
    REFERENCE: (_REFERENCE_ORDERED_PHRASES, _REFERENCE_PHRASE_TO_INTENT),
    OVERWRITE_CONFIRM: (_OVERWRITE_CONFIRM_ORDERED_PHRASES, _OVERWRITE_CONFIRM_PHRASE_TO_INTENT),
    REPLACE_CONFIRM: (_REPLACE_CONFIRM_ORDERED_PHRASES, _REPLACE_CONFIRM_PHRASE_TO_INTENT),
    PASSWORD_PROMPT: (_PASSWORD_PROMPT_ORDERED_PHRASES, _PASSWORD_PROMPT_PHRASE_TO_INTENT),
    FILE_TOOL: (_FILE_TOOL_ORDERED_PHRASES, _FILE_TOOL_PHRASE_TO_INTENT),
    ORGANISE_INSERT: (_ORGANISE_INSERT_ORDERED_PHRASES, _ORGANISE_INSERT_PHRASE_TO_INTENT),
    ORGANISE: (_ORGANISE_ORDERED_PHRASES, _ORGANISE_PHRASE_TO_INTENT),
}


def _vocabulary_from_phrases(phrases: dict[str, tuple[str, ...]]) -> list[str]:
    words: set[str] = set()
    for phrasings in phrases.values():
        for phrasing in phrasings:
            words.update(phrasing.split())
    return sorted(words)


GLOBAL_VOCABULARY: list[str] = _vocabulary_from_phrases(GLOBAL_PHRASES)

# What a modal scope in `MODAL_ALLOWED_GLOBALS` is allowed to hear of the
# globals, instead of all of `GLOBAL_VOCABULARY`.
_MODAL_GLOBAL_VOCABULARY: dict[str, list[str]] = {
    context: _vocabulary_from_phrases({i: GLOBAL_PHRASES[i] for i in allowed})
    for context, allowed in MODAL_ALLOWED_GLOBALS.items()
}

# Per-context scoped vocabulary, on top of the globals every context gets.
# `DICTATION`'s entry here is never actually handed to the recognizer — Api.
# _refresh_voice_vocabulary special-cases this context to run Vosk
# open-vocabulary instead (`VoiceEngine.set_vocabulary(None)`) — but it is
# still filled in below rather than left absent, so `vocabulary_for` and
# `resolve` agree on what this context's fixed phrases are, and so a future
# caller of `vocabulary_for` that is not `Api` does not silently get an empty
# scoped set for a context that does, in fact, have one.
_CONTEXT_VOCABULARY: dict[str, list[str]] = {
    READING: command_grammar.VOCABULARY,
    HOME: sorted(
        set(_vocabulary_from_phrases(HOME_PHRASES))
        | {word for prefix in OPEN_NUMBER_PREFIXES for word in prefix.split()}
        | set(_PICKER_NUMBER_WORDS)
    ),
    SETTINGS: _vocabulary_from_phrases(SETTINGS_PHRASES),
    PICKER: sorted(set(_vocabulary_from_phrases(PICKER_PHRASES)) | set(_PICKER_NUMBER_WORDS)),
    OPEN_DIALOG: sorted(set(_vocabulary_from_phrases(OPEN_DIALOG_PHRASES)) | set(_PICKER_NUMBER_WORDS)),
    SAVE_DIALOG: sorted(set(_vocabulary_from_phrases(SAVE_DIALOG_PHRASES)) | set(_PICKER_NUMBER_WORDS)),
    DICTATION: _vocabulary_from_phrases(DICTATION_PHRASES),
    REMOVE_CONFIRM: _vocabulary_from_phrases(REMOVE_CONFIRM_PHRASES),
    SAVE_CONFIRM: _vocabulary_from_phrases(SAVE_CONFIRM_PHRASES),
    REFERENCE: _vocabulary_from_phrases(REFERENCE_PHRASES),
    OVERWRITE_CONFIRM: _vocabulary_from_phrases(OVERWRITE_CONFIRM_PHRASES),
    REPLACE_CONFIRM: _vocabulary_from_phrases(REPLACE_CONFIRM_PHRASES),
    PASSWORD_PROMPT: _vocabulary_from_phrases(PASSWORD_PROMPT_PHRASES),
    FILE_TOOL: sorted(set(_vocabulary_from_phrases(FILE_TOOL_PHRASES)) | set(_PICKER_NUMBER_WORDS)),
    ORGANISE_INSERT: sorted(
        set(_vocabulary_from_phrases(ORGANISE_INSERT_PHRASES)) | set(_PICKER_NUMBER_WORDS)
    ),
    ORGANISE: _vocabulary_from_phrases(ORGANISE_PHRASES),
}


# How far the numbered rows of a picker, file dialog or file-tool list are
# generated as phrases ("open number twelve", "twelve"). No list is capped in
# the code (Recent is ten; a folder such as Downloads can hold hundreds), and
# the number readers take any number, so the grammar goes as far as a number
# can be said. Measured: about 1,900 phrases, 4-10 ms to build a recognizer.
ROW_NUMBER_LIMIT = command_grammar.MAX_SPOKEN_NUMBER

# Which contexts read a spoken row number, and with what lead ("" = bare).
_ROW_NUMBER_PREFIXES: dict[str, tuple[str, ...]] = {
    HOME: OPEN_NUMBER_PREFIXES,
    PICKER: ("",),
    OPEN_DIALOG: ("",),
    SAVE_DIALOG: ("",),
    FILE_TOOL: ("",),
    ORGANISE_INSERT: ("",),
}

_PHRASE_TABLE_BY_CONTEXT: dict[str, dict[str, tuple[str, ...]]] = {
    HOME: HOME_PHRASES,
    SETTINGS: SETTINGS_PHRASES,
    PICKER: PICKER_PHRASES,
    OPEN_DIALOG: OPEN_DIALOG_PHRASES,
    SAVE_DIALOG: SAVE_DIALOG_PHRASES,
    DICTATION: DICTATION_PHRASES,
    REMOVE_CONFIRM: REMOVE_CONFIRM_PHRASES,
    SAVE_CONFIRM: SAVE_CONFIRM_PHRASES,
    REFERENCE: REFERENCE_PHRASES,
    OVERWRITE_CONFIRM: OVERWRITE_CONFIRM_PHRASES,
    REPLACE_CONFIRM: REPLACE_CONFIRM_PHRASES,
    PASSWORD_PROMPT: PASSWORD_PROMPT_PHRASES,
    FILE_TOOL: FILE_TOOL_PHRASES,
    ORGANISE_INSERT: ORGANISE_INSERT_PHRASES,
    ORGANISE: ORGANISE_PHRASES,
}


def _table_phrases(table: dict[str, tuple[str, ...]]) -> set[str]:
    return {phrasing for phrasings in table.values() for phrasing in phrasings}


def grammar_for(context: str, page_count: int = 0) -> list[str]:
    """See `_grammar_for`; a fresh list each call, from a cache (it is
    rebuilt on every key press, and depends on nothing else)."""
    return list(_grammar_for(context, page_count))


@functools.lru_cache(maxsize=4 * command_grammar.GRAMMAR_CACHE_SIZE)
def _grammar_for(context: str, page_count: int) -> tuple[str, ...]:
    """The whole phrases the recognizer may return while `context` is active:
    the global commands it allows, its own table, and its numbered phrases
    (rows up to `ROW_NUMBER_LIMIT`; in `READING`, "go to page N" up to
    `page_count`, the open document's length).

    This, not `vocabulary_for`'s words, is what `VoiceScope.refresh` hands to
    `VoiceEngine.set_vocabulary` (see `command_grammar.grammar_phrases` for
    why phrases). The visible page's words are not here: they are only
    listened for in the markup pass (`command_grammar.markup_grammar`).
    """
    allowed = MODAL_ALLOWED_GLOBALS.get(context)
    globals_heard = {
        phrasing
        for intent, phrasings in GLOBAL_PHRASES.items()
        if allowed is None or intent in allowed
        for phrasing in phrasings
    }
    if context == READING:
        scoped = set(command_grammar.grammar_phrases(page_count))
    else:
        scoped = _table_phrases(_PHRASE_TABLE_BY_CONTEXT.get(context, {}))
    prefixes = _ROW_NUMBER_PREFIXES.get(context)
    if prefixes:
        scoped |= set(command_grammar.number_phrases(prefixes, ROW_NUMBER_LIMIT))
    return tuple(sorted(globals_heard | scoped))


def vocabulary_for(context: str) -> list[str]:
    """Every word the recognizer needs to hear while `context` is active.

    `engine.py` pins its recognizer to exactly this list, the same way it
    already does with `command_grammar.VOCABULARY` — this is what makes a
    context change take effect: `Api.set_voice_context` calls this and hands
    the result to `VoiceEngine.set_vocabulary`.
    """
    scoped = _CONTEXT_VOCABULARY.get(context, [])
    globals_heard = _MODAL_GLOBAL_VOCABULARY.get(context, GLOBAL_VOCABULARY)
    return sorted(set(globals_heard) | set(scoped))


def _match_phrases(
    text: str, ordered_phrases: tuple[str, ...], phrase_to_intent: dict[str, str]
) -> dict | None:
    """`command_grammar.parse`'s shape, for any fixed-phrase table here."""
    # Reuses `command_grammar`'s own normalization rather than a second copy
    # of the same character-filtering rules, which could otherwise drift
    # from what the reading grammar treats as equivalent.
    words = command_grammar._normalize(text)
    if not words:
        return None
    phrase = " ".join(words)
    match = fuzzy.best_match(phrase, ordered_phrases)
    if match is None:
        return None
    matched, score = match
    return {
        "intent": phrase_to_intent[matched],
        "phrase": phrase,
        "matched": matched,
        "score": score,
    }


def _match_global(text: str, context: str | None = None) -> dict | None:
    command = _match_phrases(text, _GLOBAL_ORDERED_PHRASES, _GLOBAL_PHRASE_TO_INTENT)
    allowed = MODAL_ALLOWED_GLOBALS.get(context)
    if command is not None and allowed is not None and command["intent"] not in allowed:
        return None
    return command


def _parse_spoken_number(text: str) -> tuple[int, str] | None:
    """`(index, normalized phrase)` if `text` is nothing but a bare spoken
    number ("three", "twenty one", "3") — the shared reading shared by
    `_parse_picker_number` and `_parse_dialog_number` below, since a numbered
    row means the same thing (badge/row `N`) whether it is `PICKER`'s or a
    file dialog's. Reuses `command_grammar`'s own normalization/number-
    reading helpers rather than a second copy of them.
    """
    words = command_grammar._normalize(text)
    # "and" is swept in alongside the digits, the same as `_parse_goto`: "one
    # hundred and five" is one spoken number, and rejecting it here over a
    # filler word would make a page count above a hundred unreachable.
    if not words or not all(
        command_grammar._is_number_word(w) or w == command_grammar._FILLER for w in words
    ):
        return None
    index = command_grammar._words_to_number(words)
    if index is None or index < 1:
        return None
    return index, " ".join(words)


def _parse_picker_number(text: str) -> dict | None:
    """A bare spoken number selects that `PICKER` badge.

    Unlike `command_grammar._parse_goto`, no lead phrase is required before
    the number: `GOTO_PAGE` treats a bare number cautiously because it could
    be heard anywhere, mid-conversation, but `picker` is only ever active
    while numbered badges are already on screen (`docs/ARCHITECTURE.md`'s
    "Numbered-overlay picker"), so a bare number here is unambiguous — it can
    only mean "pick that one."
    """
    parsed = _parse_spoken_number(text)
    if parsed is None:
        return None
    index, phrase = parsed
    return {"intent": PICK, "index": index, "phrase": phrase, "matched": "<number>", "score": 1.0}


def _parse_open_number(text: str) -> dict | None:
    """"open number three" -> `OPEN_NUMBER` with `index` 3.

    Splits a trailing spoken number off the utterance and fuzzy-matches what
    precedes it against `OPEN_NUMBER_PREFIXES`, the way `command_grammar.
    _parse_goto` does for "go to page N". Unlike a picker's bare number this
    needs its lead phrase: nothing on screen tells the reader numbers are
    live, so a stray "three" must not open a file.
    """
    words = command_grammar._normalize(text)
    split = len(words)
    while split > 0 and (
        command_grammar._is_number_word(words[split - 1])
        or words[split - 1] == command_grammar._FILLER
    ):
        split -= 1
    lead, number_words = words[:split], words[split:]
    if not lead or not any(command_grammar._is_number_word(w) for w in number_words):
        return None
    index = command_grammar._words_to_number(number_words)
    if index is None or index < 1:
        return None
    match = fuzzy.best_match(" ".join(lead), OPEN_NUMBER_PREFIXES)
    if match is None:
        return None
    matched, score = match
    return {
        "intent": OPEN_NUMBER,
        "index": index,
        "phrase": " ".join(words),
        "matched": f"{matched} <number>",
        "score": score,
    }


def _parse_dialog_number(text: str) -> dict | None:
    """A bare spoken number selects that numbered row in `OPEN_DIALOG`/
    `SAVE_DIALOG` — the same reasoning as `_parse_picker_number`: the dialogs
    only number their rows while open, so a bare number is unambiguous."""
    parsed = _parse_spoken_number(text)
    if parsed is None:
        return None
    index, phrase = parsed
    return {
        "intent": DIALOG_PICK,
        "index": index,
        "phrase": phrase,
        "matched": "<number>",
        "score": 1.0,
    }


# Which screens read a spoken number, and how (`resolve`).
_NUMBER_PARSERS = {
    PICKER: _parse_picker_number,
    HOME: _parse_open_number,
    OPEN_DIALOG: _parse_dialog_number,
    SAVE_DIALOG: _parse_dialog_number,
    FILE_TOOL: _parse_dialog_number,
    ORGANISE_INSERT: _parse_dialog_number,
}


def _parse_in_context(context: str, text: str) -> dict | None:
    """`text` read by `context`'s own grammar alone (no globals): the reading
    grammar, or the screen's number reader and then its phrase table."""
    if context == READING:
        return command_grammar.parse(text)
    parse_number = _NUMBER_PARSERS.get(context)
    command = parse_number(text) if parse_number is not None else None
    table = _CONTEXT_PHRASE_TABLES.get(context)
    if command is None and table is not None:
        command = _match_phrases(text, *table)
    return command


def _exact_match(context: str, candidates: tuple[str, ...]) -> dict | None:
    """The first candidate, best first, that a global phrase or the screen's
    own grammar matches *exactly* (score 1.0); a global wins a tie.

    Without this pass a fuzzy global match beat an exact screen parse:
    "go to seven" is `GOTO_PAGE` 7 in the reading grammar word for word, but
    scores 0.75 against the global "go to recent", and globals were tried
    first, so saying it opened Recent files.
    """
    for candidate in candidates:
        for command in (_match_global(candidate, context), _parse_in_context(context, candidate)):
            if command is not None and command.get("score", 0.0) >= 1.0:
                return command
    return None


def resolve(context: str, text: str, alternatives: list[str] | None = None) -> dict:
    """Interpret a recognized phrase for whichever `context` is active.

    Returns `{"command": ..., "clarify": ...}` — the same shape
    `command_grammar.resolve` returns, so `Api._on_voice_result` does not
    need to know which of the two produced it.

    Global commands are tried first, across `text` and every alternative,
    the same "give Vosk's other n-best hypotheses a chance" reasoning
    Milestone 8.3 already applies within `command_grammar.resolve` — a
    global command misheard as the top guess should not be lost because a
    context grammar happened to have its own opinion about the same
    alternative. Only once no global command confidently matches does a
    context with its own scoped grammar get a turn: `READING` delegates to
    unchanged, existing `command_grammar.resolve` (with its own near-miss
    clarification tier); `HOME`, `SETTINGS` (Milestone 8.5), and
    `REMOVE_CONFIRM`/`SAVE_CONFIRM` (Milestone 8.9) try their own fixed-phrase
    table the same confident-only way global commands are matched — no clarification
    tier, for the reason `GLOBAL_PHRASES` doesn't have one either. `PICKER`
    (Milestone 8.6) additionally tries
    `_parse_picker_number` before its own fixed-phrase table, so a spoken
    number picks a badge and "cancel"/"never mind" still falls through to
    `PICKER_PHRASES`. `OPEN_DIALOG`/`SAVE_DIALOG` (Milestone 8.7) do the same
    with `_parse_dialog_number` before their own tables.

    `DICTATION` (Milestone 8.8) is handled before any of the above, and does
    not fall through to it: global matching is skipped entirely, only
    `DICTATION_PHRASES` is tried, and failing to match that returns
    `command: None` rather than continuing on to look for anything else —
    the caller (`Api._on_voice_result`) treats that `None` together with the
    original `text` as dictated content, not as "nothing was understood".
    """
    if context == DICTATION:
        for candidate in (text, *(alternatives or ())):
            command = _match_phrases(candidate, _DICTATION_ORDERED_PHRASES, _DICTATION_PHRASE_TO_INTENT)
            if command is not None:
                return {"command": command, "clarify": None}
        return {"command": None, "clarify": None}

    exact = _exact_match(context, (text, *(alternatives or ())))
    if exact is not None:
        return {"command": exact, "clarify": None}

    for candidate in (text, *(alternatives or ())):
        command = _match_global(candidate, context)
        if command is not None:
            return {"command": command, "clarify": None}

    if context == READING:
        return command_grammar.resolve(text, alternatives)

    # Vosk's ranking decides: each hypothesis, best first, is tried as this
    # screen's number and then against its own table before the next one is
    # looked at. Trying every alternative as a number first let a correctly
    # heard "home" (now "home folder") lose to the lower-ranked guess "one".
    parse_number = _NUMBER_PARSERS.get(context)
    table = _CONTEXT_PHRASE_TABLES.get(context)
    for candidate in (text, *(alternatives or ())):
        command = parse_number(candidate) if parse_number is not None else None
        if command is None and table is not None:
            command = _match_phrases(candidate, *table)
        if command is not None:
            return {"command": command, "clarify": None}

    return {"command": None, "clarify": None}
