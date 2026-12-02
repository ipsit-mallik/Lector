"""What the "What can I say?" list shows (docs/PRD.md's discoverability
requirement, built in Milestone 8, made one shared list in Milestone 8.13).

The point of this module is that the list cannot lie. Voice recognition here is
a closed grammar, not language understanding: only the phrases in
`command_grammar`'s and `router`'s tables are recognized, so the list says so,
and it is built from those tables rather than retyped beside them.

* **Every phrase, every alternate.** A command's card shows every phrase the
  recognizer accepts for it, not a sample. A list that shows two of the six ways
  to say "next page" would make the other four look like they don't work.
* **Nothing that doesn't work.** Phrases are generated from the tables, never
  typed here, and `tests/test_command_reference.py` resolves each one through
  `router.resolve` in the contexts the card names. A phrase with a variable
  (a page number, a row number, the words to highlight, a colour) is a pattern
  with a placeholder (`{page}`, `{number}`, `{words}`, `{color}`, `{opacity}`) that the page
  fills with the real range when it knows it, so the list shows "open number
  1–12", not one invented example.
* **One list for the whole app.** Every screen shows the same sections from the
  same payload; a screen differs only in which sections come first
  (`panel(context)` puts that screen's own first, then the rest in
  `_SECTION_ORDER`). A section that does not apply on the current screen says
  where it does, so the list stays complete without advertising a command the
  screen cannot act on.
* **Keyboard and mouse equivalents sit beside each entry.** The list's own
  promise is that "every command also has a button or shortcut", which is
  `docs/PRD.md`'s parity requirement restated as something the reader can check.

`tests/test_command_reference.py` also fails if a phrase in any router or
grammar table is missing from the list, so adding a command without listing it
is a test failure rather than a quiet gap.

`try_saying` (the "TRY SAYING" chips on Home's empty state) is built from the
same router tables.
"""
import re

from lector.features.voice import command_grammar as grammar
from lector.features.voice import router, wake

# Placeholders in a phrase. The page fills them in (command-reference.js):
# `{page}` and `{number}` with "1–N" (or the real range when the screen knows
# it), `{words}` with a short description of what to say.
PAGE = "{page}"
NUMBER = "{number}"
WORDS = "{words}"
COLOR = "{color}"
OPACITY = "{opacity}"

_HOME = (router.HOME,)
_SETTINGS = (router.SETTINGS,)
_READING = (router.READING,)
_SCREENS = (router.HOME, router.SETTINGS, router.READING)
_PROMPTS = (
    router.PICKER, router.OPEN_DIALOG, router.SAVE_DIALOG,
    router.REMOVE_CONFIRM, router.SAVE_CONFIRM, router.OVERWRITE_CONFIRM, router.REPLACE_CONFIRM,
    router.PASSWORD_PROMPT, router.FILE_TOOL, router.ORGANISE_INSERT,
)


def _display(phrase: str) -> str:
    """How a phrase is written for a reader. The grammar is lowercase because
    recognition is; "pdf" is an initialism and "i" is a pronoun, and
    `router.resolve` is case-insensitive, so the nicer form resolves exactly
    the same."""
    return re.sub(r"\bi\b", "I", re.sub(r"\bpdf\b", "PDF", phrase))


def _all(phrases: dict[str, tuple[str, ...]], intent: str) -> list[str]:
    """Every phrasing of `intent` in a `router`/`command_grammar` table."""
    return [_display(p) for p in phrases[intent]]


def _then(prefixes: tuple[str, ...], placeholder: str) -> list[str]:
    """A pattern per spoken lead: "go to page {page}", "page {page}", ..."""
    return [f"{_display(p)} {placeholder}" for p in prefixes]


def _command(
    phrases: list[str], description: str, equivalent: str, contexts: tuple[str, ...]
) -> dict:
    return {
        "phrases": phrases,
        "description": description,
        "equivalent": equivalent,
        "contexts": list(contexts),
    }


def _section(
    id_: str, title: str, scope_note: str, commands: list[dict], *, everywhere: bool = False
) -> dict:
    contexts = sorted({c for command in commands for c in command["contexts"]})
    return {
        "id": id_,
        "title": title,
        "contexts": contexts,
        # True for the commands that are the same on every screen they exist on:
        # they are not "this screen's own", so they never jump to the top.
        "everywhere": everywhere,
        "scope_note": scope_note,
        "commands": commands,
    }


def _anywhere() -> dict:
    g = router.GLOBAL_PHRASES
    return _section(
        "anywhere",
        "Anywhere in the app",
        "Works on Recent, Settings and the reader.",
        [
            _command(_all(g, router.OPEN_PDF), "Opens the Open PDF dialog.",
                     "Press Ctrl+O, or click Open PDF on the Home screen", _SCREENS),
            _command(_all(g, router.GO_RECENT), "Goes to your recent files.",
                     "Click Recent in the sidebar", _SCREENS),
            _command(_all(g, router.OPEN_SETTINGS), "Opens Settings.",
                     "Click Settings in the sidebar", _SCREENS),
            _command(_all(g, router.HELP), "Shows this list.",
                     'Click "What can I say?"', _SCREENS),
            _command(_all(g, router.CLOSE_APP),
                     "Quits Lector, asking about unsaved highlights first.",
                     "Click the window's close button, or Alt+F4", _SCREENS),
        ],
        everywhere=True,
    )


def _back_home() -> dict:
    return _section(
        "back_home",
        "Back to Home",
        "Works in Settings and the reader.",
        [
            _command(_all(router.GLOBAL_PHRASES, router.GO_HOME),
                     "Goes back to your library from Settings or the reader, asking about "
                     "unsaved highlights first.",
                     "Click Recent in the sidebar, or Library in the reader",
                     (router.SETTINGS, router.READING)),
        ],
        everywhere=True,
    )


def _recent() -> dict:
    h = router.HOME_PHRASES
    picker = _display(h[router.OPEN_PICKER][0])
    return _section(
        "recent",
        "Recent files",
        "Works on Recent and Favorites.",
        [
            _command(_all(h, router.OPEN_RECENT), "Opens the most recently opened file.",
                     "Click the first card in Recent", _HOME),
            _command(_all(h, router.OPEN_PICKER),
                     "Numbers every card so you can say which one to open.",
                     "Click any card in Recent", _HOME),
            _command(_then(router.OPEN_NUMBER_PREFIXES, NUMBER),
                     "Opens that numbered file, counting in the order shown. Say "
                     f"\"{picker}\" first to see the numbers.",
                     "Click the file", _HOME),
            _command(_all(h, router.REMOVE_RECENT),
                     "Removes the most recent file from Recent, after confirming — "
                     "the file on disk is never touched.",
                     "Hover the first card and click its remove icon", _HOME),
            _command(_all(h, router.REMOVE_PICKER),
                     "Numbers every card so you can say which one to remove.",
                     "Hover a card and click its remove icon", _HOME),
        ],
    )


def _favorites() -> dict:
    h = router.HOME_PHRASES
    return _section(
        "favorites",
        "Favorites",
        "Works on Recent and Favorites.",
        [
            _command(_all(h, router.OPEN_FAVORITES), "Shows your favorite files.",
                     "Click Favorites in the sidebar", _HOME),
            _command(_all(h, router.FAVORITE_RECENT),
                     "Adds the most recent file to your favorites, or removes it if it "
                     "already is one.",
                     "Click the star on the first file in Recent", _HOME),
            _command(_all(h, router.FAVORITE_PICKER),
                     "Numbers every file so you can say which one to add to or remove "
                     "from your favorites.",
                     "Click the star on any file", _HOME),
        ],
    )


def _settings_sections() -> list[dict]:
    s = router.SETTINGS_PHRASES
    scope = "Works in Settings."
    return [
        _section("theme", "Theme", scope, [
            _command(_all(s, router.THEME_LIGHT), "Switches to the light theme.",
                     "Click the Light theme card", _SETTINGS),
            _command(_all(s, router.THEME_DARK), "Switches to the dark theme.",
                     "Click the Dark theme card", _SETTINGS),
            _command(_all(s, router.THEME_SEPIA), "Switches to the sepia theme.",
                     "Click the Sepia theme card", _SETTINGS),
        ]),
        _section("save", "When I save highlights", scope, [
            _command(_all(s, router.SAVE_COPY),
                     'Sets "save a copy" as the default for saving highlights.',
                     'Click "Save a copy"', _SETTINGS),
            _command(_all(s, router.SAVE_OVERWRITE),
                     'Sets "overwrite the original" as the default, after you say '
                     f'"{_display(router.OVERWRITE_CONFIRM_PHRASES[router.CONFIRM_OVERWRITE][0])}" '
                     "— it rewrites your own PDFs, so it asks first.",
                     'Click "Overwrite the original"', _SETTINGS),
        ]),
        _section("reopen", "When I reopen a PDF", scope, [
            _command(_all(s, router.REOPEN_CONTINUE),
                     "Sets reopening a PDF from Recent to continue where you left off.",
                     'Click "Continue where I left off"', _SETTINGS),
            _command(_all(s, router.REOPEN_START),
                     "Sets reopening a PDF from Recent to always start at page 1.",
                     'Click "Always start at the beginning"', _SETTINGS),
        ]),
    ]


def _reading_sections() -> list[dict]:
    p = grammar.PHRASES
    g = router.GLOBAL_PHRASES
    scope = "Works in the reader."
    return [
        _section("moving", "Moving around", scope, [
            _command(_all(p, grammar.NEXT_PAGE), "One page forward.", "→ or Page Down", _READING),
            _command(_all(p, grammar.PREV_PAGE), "One page back.", "← or Page Up", _READING),
            _command(_then(grammar.GOTO_PREFIXES, PAGE),
                     "Jumps straight to that page. Say the number however you like — "
                     "\"twelve\" and \"one hundred and five\" both work.",
                     "Type the page number in the toolbar", _READING),
            _command(_all(p, grammar.SCROLL_DOWN),
                     "Nudges down most of a screen, keeping the line you were on in view.",
                     "↓", _READING),
            _command(_all(p, grammar.SCROLL_UP), "The same, upwards.", "↑", _READING),
        ]),
        _section("panel", "Outline, pages and progress", scope, [
            _command(_all(p, grammar.SHOW_OUTLINE),
                     "Opens the outline beside the page and numbers its entries: say "
                     "a number to jump there. Shows the pages instead when the PDF has "
                     "no outline.",
                     "Click the outline button at the top left, then an entry", _READING),
            _command(_all(p, grammar.SHOW_PAGES),
                     "Opens the page thumbnails beside the page, numbered by page: say "
                     "a number to jump there.",
                     "Click the outline button, then Pages", _READING),
            _command(_all(p, grammar.HIDE_OUTLINE), "Closes the outline and pages panel.",
                     "Click the outline button again", _READING),
            _command(_all(p, grammar.TOGGLE_PROGRESS_BAR),
                     "Shows or hides the progress bar on the left edge.",
                     "Settings, Reading, Progress bar", _READING),
        ]),
        _section("focus", "Focus mode", scope, [
            _command(_all(p, grammar.FOCUS_MODE),
                     "Hides the header, the toolbar and the status bar so the page has "
                     "the window. While you speak a command, a small listening pill "
                     "still shows at the bottom.",
                     "F11, or the button at the header's right end", _READING),
            _command(_all(p, grammar.EXIT_FOCUS_MODE),
                     "Brings them back. Point at the top edge of the window to see the "
                     "header for a moment without leaving.",
                     "Esc or F11, or that button in the header", _READING),
        ]),
        _section("zoom", "Zoom", scope, [
            _command(_all(p, grammar.FIT_WIDTH),
                     "Makes the page as wide as the space beside the toolbar, and keeps "
                     "it that way as the window or the outline panel changes size.",
                     "Ctrl+2, or click the zoom percentage, then Fit width", _READING),
            _command(_all(p, grammar.FIT_PAGE),
                     "Fits the whole page in view, and keeps it fitted the same way.",
                     "Ctrl+0, or click the zoom percentage, then Fit page", _READING),
            _command(_all(p, grammar.ACTUAL_SIZE),
                     "Shows the page at 100%.",
                     "Ctrl+1, or click the zoom percentage, then 100%", _READING),
        ]),
        _section("highlighting", "Highlighting", scope, [
            _command(_then(grammar.HIGHLIGHT_TRIGGERS, WORDS),
                     "Say a few words you can see on screen and they are highlighted. "
                     "Only what is actually visible is searched, so the same phrase "
                     "elsewhere in the document is never what gets marked.",
                     "Press H, then drag across the text", _READING),
            _command(_then(grammar.HIGHLIGHT_SENTENCE_TRIGGERS, WORDS),
                     "The same, extended out to the sentence those words sit in.",
                     "Drag across the whole sentence", _READING),
            _command(_then(grammar.UNDERLINE_TRIGGERS + grammar.UNDERLINE_SENTENCE_TRIGGERS, WORDS),
                     "The same words found the same way, underlined instead of "
                     "highlighted.",
                     "Press U, then drag across the text", _READING),
            _command(_then(grammar.STRIKETHROUGH_TRIGGERS + grammar.STRIKETHROUGH_SENTENCE_TRIGGERS,
                           WORDS),
                     "The same words found the same way, with a line through them.",
                     "Press S, then drag across the text", _READING),
            _command([f"{lead} {grammar.HIGHLIGHT_COLOR_JOINER} {COLOR}"
                      for lead in _then(tuple(trigger for _, trigger in grammar._HIGHLIGHT_TRIGGERS),
                                        WORDS)],
                     "Any of the above in that color, this once. The color new "
                     "highlights use stays as it was.",
                     "Pick the color from the color under the highlight tool, then drag",
                     _READING),
            _command(_then(grammar.HIGHLIGHT_COLOR_PREFIXES, COLOR),
                     "Makes that the color every new highlight, underline and "
                     "strikethrough is drawn in, until you change it again — it is "
                     "remembered next time you open Lector.",
                     "Click the color under the highlight tool and pick one", _READING),
            _command(_all(p, grammar.HIGHLIGHT_MODE),
                     "Turns the highlight tool on, highlighting.",
                     "Press H, or choose Highlight from the badge on the highlight tool",
                     _READING),
            _command(_all(p, grammar.UNDERLINE_MODE),
                     "Turns the highlight tool on, underlining.",
                     "Press U, or choose Underline from the badge on the highlight tool",
                     _READING),
            _command(_all(p, grammar.STRIKETHROUGH_MODE),
                     "Turns the highlight tool on, striking through.",
                     "Press S, or choose Strikethrough from the badge on the highlight tool",
                     _READING),
            _command([f"{grammar.OPACITY_PREFIX} {OPACITY}",
                      f"{grammar.OPACITY_PREFIX} {OPACITY} {grammar.OPACITY_SUFFIX}"],
                     "Sets how strong the style you are using is drawn, in tens from "
                     "20 to 100. Each style keeps its own; drawings use the "
                     "highlight's.",
                     "Click the color under the highlight tool, then the Opacity slider",
                     _READING),
            _command(_all(p, grammar.THICKER),
                     "Draws on pictures and blank paper one thickness wider.",
                     "Click the color under the highlight tool, then a thickness",
                     _READING),
            _command(_all(p, grammar.THINNER),
                     "One thickness narrower.",
                     "Click the color under the highlight tool, then a thickness",
                     _READING),
        ]),
        _section("undo_redo", "Undo and redo", scope, [
            _command(_all(g, router.UNDO), "Takes back the last highlight change.",
                     "Press Ctrl+Z, or click Undo in the toolbar", _READING),
            _command(_all(g, router.REDO), "Puts back what you just took back.",
                     "Press Ctrl+Shift+Z or Ctrl+Y, or click Redo in the toolbar", _READING),
        ]),
        _section("files", "Files", "Works in the reader, and on Home where it says so.", [
            _command(_all(p, grammar.COMPRESS_FILE),
                     "Opens Compress: makes a smaller copy, mostly by shrinking its "
                     "images. Choose how much, then say \"confirm\".",
                     "Click ⋯ at the header's right end, then Compress", _READING),
            _command(_all(p, grammar.MAKE_SEARCHABLE),
                     "Opens Make searchable: adds text to scanned pages in a new copy, "
                     "so they can be searched and selected anywhere.",
                     "Click ⋯ at the header's right end, then Make searchable", _READING),
            _command(_all(p, grammar.EXPORT_IMAGES),
                     "Opens Export as images: saves pages as PNG or JPEG files in a new "
                     "folder.",
                     "Click ⋯ at the header's right end, then Export as images", _READING),
            _command(_all(p, grammar.ORGANISE_PAGES),
                     "Opens Organise pages: rotate, delete, reorder, extract or insert "
                     "pages. Nothing changes until you say \"done\".",
                     "Press Ctrl+Shift+O, or click ⋯ at the header's right end, then "
                     "Organise pages", _READING),
            _command(_all(router.HOME_PHRASES, router.COMBINE_FILES),
                     "On Home, opens Combine files: joins several PDFs and images into "
                     "one new PDF.",
                     "Click Tools in the sidebar, then Combine files", _HOME),
            _command(_all(router.HOME_PHRASES, router.SPLIT_PDF),
                     "On Home, opens Split: asks which PDF, then breaks it into several, "
                     "every so many pages or by page ranges.",
                     "Click Tools in the sidebar, then Split", _HOME),
        ]),
        _organising(),
        _section("app", "The app itself", "Works in the reader, and on Home where it says so.", [
            _command(_all(p, grammar.SAVE),
                     "Asks how to save — a copy, or over the original. Nothing is "
                     "written to your file until you say so.",
                     "Ctrl+S, or Save in the ⋯ menu", _READING),
            _command(_all(router.HOME_PHRASES, router.OPEN_TOOLS),
                     "On Home, shows the file tools: Compress, Make searchable, Export as "
                     "images, Convert to PDF, Organise pages, Combine files and Split.",
                     "Click Tools in the sidebar", _HOME),
        ]),
    ]


def _organising() -> dict:
    o = router.ORGANISE_PHRASES
    g = router.GLOBAL_PHRASES
    here = (router.ORGANISE,)
    return _section("organising", "Organising pages", "Works while Organise pages is open.", [
        _command(_all(o, router.ORGANISE_DONE),
                 "Applies your page changes and goes back to reading.",
                 "Click Done", here),
        _command(_all(o, router.CANCEL),
                 "Goes back to reading without changing the pages. With changes, "
                 "asks first: \"confirm\" discards them, \"cancel\" keeps editing.",
                 "Click Cancel, or press Esc", here),
        _command(_all(o, router.SELECT_ALL), "Selects every page.",
                 "Press Ctrl+A, or tick Select all", here),
        _command(_all(o, router.SELECT_NONE), "Clears the selection.",
                 "Untick Select all, or click the space between rows of pages", here),
        _command(_all(o, router.ROTATE_LEFT),
                 "Turns the selected pages a quarter turn to the left.",
                 "Click Rotate left, or a page's own rotate button", here),
        _command(_all(o, router.ROTATE_RIGHT),
                 "Turns the selected pages a quarter turn to the right.",
                 "Click Rotate right, or a page's own rotate button", here),
        _command(_all(o, router.DELETE_PAGES),
                 "Asks before deleting the selected pages: \"confirm\" deletes them, "
                 "\"cancel\" keeps them.",
                 "Press Delete, click Delete, or a page's own delete button", here),
        _command(_all(g, router.UNDO), "Takes back your last page change.",
                 "Press Ctrl+Z, or click Undo", here),
        _command(_all(g, router.REDO), "Puts back what you just took back.",
                 "Press Ctrl+Y, or click Redo", here),
    ])


def _this_list() -> dict:
    g = router.GLOBAL_PHRASES
    d = router.DICTATION_PHRASES
    return _section(
        "this_list",
        "In this list",
        "Works while this list is open.",
        [
            _command(_all(router.REFERENCE_PHRASES, router.CANCEL),
                     "Closes this list.", "Click Got it or the ×, or press Esc",
                     (router.REFERENCE,)),
            _command(_all(g, router.START_DICTATION),
                     "Starts dictating into the search box: say the words to look for.",
                     "Click the search box and type", (router.REFERENCE,)),
            _command(_all(d, router.STOP_DICTATION),
                     "Stops dictating and keeps what was heard in the search box.",
                     "Keep typing in the search box", (router.DICTATION,)),
            _command(_all(d, router.CANCEL),
                     "Stops dictating and puts back what the search box held before.",
                     "Select the text and delete it", (router.DICTATION,)),
        ],
    )


def _prompts() -> dict:
    o = router.OPEN_DIALOG_PHRASES
    dialogs = (router.OPEN_DIALOG, router.SAVE_DIALOG)
    quick = [
        _command(_all(o, intent), f"Goes to your {label} folder.", f"Click {label}", dialogs)
        for intent, label in (
            (router.DIALOG_HOME, "Home"), (router.DIALOG_DESKTOP, "Desktop"),
            (router.DIALOG_DOCUMENTS, "Documents"), (router.DIALOG_DOWNLOADS, "Downloads"),
        )
    ]
    return _section(
        "prompts",
        "In dialogs and numbered lists",
        "Works only while a dialog or a numbered list is showing.",
        [
            _command([NUMBER],
                     "Picks that numbered item — a card after \"pick a file\", an entry in the "
                     "reader's outline or pages after \"show outline\" or \"show pages\", a "
                     "row in the Open PDF and Save a copy dialogs, or an option in a file "
                     "tool's dialog (counted from the top; in Insert pages, from the left).",
                     "Click the item", (router.PICKER, *dialogs, router.FILE_TOOL, router.ORGANISE_INSERT)),
            _command(_all(o, router.CANCEL),
                     "Leaves the dialog or numbered list without doing anything. While a file "
                     "tool is working, stops it; nothing is written.",
                     "Click Cancel, or press Esc", _PROMPTS),
            _command(_all(router.FILE_TOOL_PHRASES, router.TOOL_CONFIRM),
                     "In a file tool's dialog, presses its main button: Compress, Make "
                     "searchable, Export, Create PDF, Continue, Done or Insert.",
                     "Click the button, or press Enter", (router.FILE_TOOL, router.ORGANISE_INSERT)),
            _command([*_all(router.ORGANISE_INSERT_PHRASES, router.INSERT_AT_START),
                      *_all(router.ORGANISE_INSERT_PHRASES, router.INSERT_BEFORE),
                      *_all(router.ORGANISE_INSERT_PHRASES, router.INSERT_AFTER),
                      *_all(router.ORGANISE_INSERT_PHRASES, router.INSERT_AT_END)],
                     "In Insert pages, chooses where the new pages go. Before and after the "
                     "selection are offered only when pages are selected.",
                     "Click the place, or use the arrow keys", (router.ORGANISE_INSERT,)),
            _command(_all(o, router.DIALOG_UP), "Goes up to the parent folder.",
                     "Click the parent folder in the path above the list", dialogs),
            *quick,
            _command(_all(router.SAVE_DIALOG_PHRASES, router.DIALOG_CONFIRM),
                     "Saves the copy in the folder you are looking at.",
                     "Click Save", (router.SAVE_DIALOG,)),
            _command(_all(router.REMOVE_CONFIRM_PHRASES, router.CONFIRM_REMOVE),
                     "Confirms removing the file from Recent.", "Click Remove",
                     (router.REMOVE_CONFIRM,)),
            _command([*_all(router.SAVE_CONFIRM_PHRASES, router.SAVE_COPY),
                      *_all(router.SAVE_CONFIRM_PHRASES, router.SAVE_OVERWRITE)],
                     "In the Save changes dialog, picks that way of saving.",
                     "Click the option, then Save", (router.SAVE_CONFIRM,)),
            _command(_all(router.SAVE_CONFIRM_PHRASES, router.DONT_SAVE),
                     "In the Save changes dialog, leaves without saving.",
                     "Click Don't Save", (router.SAVE_CONFIRM,)),
            _command(_all(router.OVERWRITE_CONFIRM_PHRASES, router.CONFIRM_OVERWRITE),
                     "Confirms making \"overwrite the original\" the default.",
                     "Click Overwrite the original", (router.OVERWRITE_CONFIRM,)),
            _command(_all(router.REPLACE_CONFIRM_PHRASES, router.CONFIRM_REPLACE),
                     "Replaces the file that already has the name you chose for a copy.",
                     "Click Replace", (router.REPLACE_CONFIRM,)),
        ],
    )


# The one fixed order, everywhere. A screen's own sections are moved to the
# front of it (see `sections`); the rest keep this order.
_SECTION_ORDER: tuple[str, ...] = (
    "anywhere", "back_home", "recent", "favorites", "theme", "save", "reopen",
    "moving", "panel", "focus", "zoom", "highlighting", "undo_redo", "files", "organising", "app",
    "this_list", "prompts",
)


def _all_sections() -> list[dict]:
    built = [
        _anywhere(), _back_home(), _recent(), _favorites(),
        *_settings_sections(), *_reading_sections(), _this_list(), _prompts(),
    ]
    by_id = {section["id"]: section for section in built}
    assert set(by_id) == set(_SECTION_ORDER), "a section is missing from _SECTION_ORDER"
    return [by_id[id_] for id_ in _SECTION_ORDER]


def sections(context: str = router.READING) -> list[dict]:
    """Every section, for `context`'s screen: its own first, then the rest in the
    one fixed order. Each carries `available` (does this section's commands work
    on this screen) so the page can say where the others do.

    Built per call rather than frozen at import so a change to the grammar is
    reflected without a restart — this is read once when the list opens, so the
    cost is irrelevant next to the drift it prevents.
    """
    screen = context if context in _SCREENS else router.READING
    built = _all_sections()
    for section in built:
        # Organise pages is a mode of the reader: its section is the reader's
        # own (it says it works while Organise is open), and the reader puts
        # it first while Organise is (command-reference.js's focusSection).
        here = {screen, router.ORGANISE} if screen == router.READING else {screen}
        section["available"] = bool(here & set(section["contexts"]))
    own = [s for s in built if s["available"] and not s["everywhere"]]
    rest = [s for s in built if s not in own]
    return [*own, *rest]


def commands(context: str = router.READING) -> list[dict]:
    """Every command card in `sections(context)`, flattened."""
    return [command for section in sections(context) for command in section["commands"]]


# Which global commands the empty-state "TRY SAYING" chips suggest, per
# context, in display order. Only the first phrasing of each is shown.
_TRY_SAYING: dict[str, tuple[str, ...]] = {
    router.HOME: (router.OPEN_PDF, router.HELP, router.OPEN_SETTINGS),
}


def try_saying(context: str) -> list[str]:
    """Phrases worth suggesting to a reader who has nothing open yet.

    Read from `router.GLOBAL_PHRASES` rather than typed beside the UI, so a
    chip can only ever be a phrase the router accepts. `[]` for a context with
    no suggestions, and the frontend then shows no "TRY SAYING" row at all.
    """
    return [_display(router.GLOBAL_PHRASES[intent][0]) for intent in _TRY_SAYING.get(context, ())]


def panel(context: str = router.READING) -> dict:
    """Everything the list needs, including how to start talking at all.

    `context` is whichever `router` context is active when the list opens
    (`Api.get_command_reference` passes its own `self._voice_context`), which
    decides only the order and which sections say "works elsewhere".

    The activation line is part of the payload rather than hardcoded in the
    frontend because it names the wake phrase, and the phrase has exactly one
    home (`wake.py`).
    """
    return {
        "context": context if context in _SCREENS else router.READING,
        "sections": sections(context),
        "try_saying": try_saying(context),
        # What `{color}` stands for, from the grammar's own list.
        "highlight_colors": list(grammar.HIGHLIGHT_COLORS),
        # What `{opacity}` stands for: the opacity slider's tick values.
        "opacity_values": list(grammar.OPACITY_VALUES),
        "wake_phrase": wake.WAKE_PHRASE,
        "wake_phrase_display": wake.WAKE_PHRASE_DISPLAY,
        "push_to_talk_key": "Space",
    }
