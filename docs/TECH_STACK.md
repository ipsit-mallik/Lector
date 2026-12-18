# Tech Stack

## Language

**Python.** Matches existing developer comfort; avoids adding a new language's learning curve on top of an already ambitious solo project.

## Desktop GUI: pywebview (HTML/CSS/JS frontend, Python backend) — supersedes PySide6

**Revision note (post-Milestone 4):** PySide6/Qt was the original choice and was implemented through Milestone 4. It was replaced after repeated, verified failures to translate `docs/DESIGN_SYSTEM.md` into correct QSS — including native-decorated dialogs appearing instead of frameless overlays, unstyled default radio indicators, and unbound selection-state borders, surviving multiple attempts with explicit literal values (exact hex codes, pixel sizes, pseudo-state selectors). The root cause was the QSS *translation step* itself, not any single prompt being underspecified. Switching to pywebview removes that translation step: the actual `.dc.html`/CSS mockup files can be used close to as-is, rather than re-implemented in a different styling language each time.

pywebview embeds the OS's already-installed native webview (WebView2 on Windows, WKWebView on Mac) to render real HTML/CSS/JS — it does **not** bundle Chromium, so it does not reintroduce the Electron-style bloat this project explicitly rejected. Python remains the application's owning process; the webview is embedded inside it, not a separate app.

- **PDF pages**: still rendered by PyMuPDF (unchanged), then handed to the HTML view as images (PNG/base64) rather than drawn via `QPainter`.
- **Focus indicator & highlight overlays**: PyMuPDF's word/line bounding boxes (PDF point-coordinates) are translated into absolutely-positioned, scaled `<div>` overlays in CSS (and, for freehand strokes, an SVG whose viewBox is the page in points) — a more direct mapping than Qt's `QGraphicsView` coordinate work, and CSS transitions handle focus-box movement animation without manual `QPropertyAnimation`.
- **Python↔JS bridge**: carries discrete events only (a voice command firing, a highlight committed, a page turn) — not a continuous per-frame stream. This bounds the indirection cost to something acceptable for this interaction pattern; it would not be acceptable for something needing per-frame two-way sync.
- **Window chrome on Windows**: pywebview 6's `icon=` only applies on GTK/Qt and it exposes no caption-colour API, so `src/lector/shared/window_chrome.py` sets the app icon (`WM_SETICON`, plus an explicit AppUserModelID so the taskbar doesn't group Lector under python.exe) and the title-bar colours (`DwmSetWindowAttribute`, Windows 11 only — a harmless no-op on Windows 10) directly through `ctypes`. There is no new dependency. A frameless custom title bar was considered and rejected: on Windows it gives up Snap Layouts, the native resize border and the window shadow, for no gain over a correctly coloured native caption.
- **Serving the pages**: Lector serves `frontend/` itself (`src/lector/shared/frontend_server.py`, standard library `http.server`, no new dependency) instead of using pywebview's built-in server. pywebview's always takes port 42001, and on Windows a second process could bind that port too and get the first one's pages. Lector's binds `127.0.0.1` on a port the OS picks fresh each launch, with exclusive use. It sends `Cache-Control: no-store`, and it writes the saved theme into each page's `<html data-theme>` as it sends it, so the first frame is in the right theme. It answers only requests addressed to `127.0.0.1:<its port>` (anything else gets 421), so a web page that points its own domain at 127.0.0.1 (DNS rebinding) can't read what it serves. A new port every launch means a new web origin every launch, so **nothing that must survive a restart may live in web storage** (`localStorage`, `IndexedDB`); notes passed between pages within one launch use `sessionStorage`.
- **One running copy**: `src/lector/shared/single_instance.py` holds a per-user named pipe (a Unix socket on Mac) for as long as Lector runs. A second launch hands it the file it was started with, if any (`python -m lector some.pdf`), and exits; the running copy comes to the front and opens that file as if it had been dropped on the window. The pipe name can be guessed, and on Windows any account can create it, so both ends first prove they hold a per-user key (`instance.key` in the settings folder, made on first launch) with `multiprocessing`'s HMAC challenge, before any path is sent. A program that grabbed the name first learns nothing and can't have Lector open a file; it can still keep Lector from starting while it holds the name.
- **Known caveat**: on a genuinely bare-bones Windows install, the WebView2 Runtime may need a small (~2MB) redistributable installed alongside the app if not already present (it ships with Windows 10/11 and current Edge by default). Far short of a Chromium-bundle concern, but worth knowing at packaging time.

Rejected alternatives and why (unchanged from the original evaluation, PySide6 included, now itself rejected for the reason above):
- **Tkinter** — too primitive for the required canvas/overlay UI.
- **Kivy** — mobile-first, awkward fit for desktop.
- **Electron** — bundles Chromium, directly contradicts the lightweight-install goal.
- **Tauri** — lighter than Electron, but requires Rust + a web frontend, discarding the Python-comfort advantage.
- **Fully separate native codebases per OS** — unrealistic maintenance burden for a solo developer.
- **PySide6/Qt** — see revision note above.

## PDF rendering & annotation: PyMuPDF (`import pymupdf`)

The only library that provides page rendering, word/line-level bounding-box extraction, AND real PDF annotation writing in one dependency. Avoids stitching together a separate rendering library (e.g. PDFium) with a separate annotation-writing approach.

## File tools (compress, convert, organise pages): PyMuPDF only

The file tools in `docs/PRD.md` ("Post-v1: file tools") use what is already installed, so they add no dependency:

- **Compress:** `Document.save(garbage=4, deflate=True, clean=True)` for the lossless part, `Document.subset_fonts()`, and image resampling and recompression with `Document.rewrite_images()`. It is one call for the whole document, which is why Compress reports progress by phase rather than by page. No Pillow.
  - **What the pinned 1.28.2's `rewrite_images` supports** (checked against its source): `rewrite_images(dpi_threshold, dpi_target, quality, lossy, lossless, bitonal, color, gray, set_to_gray, options)`. Quality (`quality`, JPEG 0–100) and resolution (`dpi_threshold`/`dpi_target`, per image as drawn) are there. **Grey:** `set_to_gray=True` exists but only calls `Document.recolor(1)` on every page first: the whole document, text and vector colours included, which is not what black-and-white pages means (only scanned pages lose colour). **1-bit:** `bitonal` only says whether images that are already 1-bit are processed (`FZ_RECOMPRESS_FAX`); nothing turns a colour or grey image into a 1-bit one. Lector passes its own `PdfImageRewriterOptions` (bicubic resampling, JPEG only when smaller, 1-bit images never touched) for the resolution and quality part. It writes each image it changes as a new object.
  - **The fallback, for grey and 1-bit scanned pages:** each image that covers most of a page is decoded with `Pixmap(doc, xref)`, made grey (`Pixmap(csGRAY, …)`), resampled (`Pixmap(pix, w, h, None)`) and written back with `Document.update_stream` and its keys set (`/DCTDecode` grey JPEG from `Pixmap.tobytes("jpeg")`; or 1-bit, thresholded, `/CCITTFaxDecode` G4). The pinned PyMuPDF has no 1-bit output of its own (`Pixmap.tobytes("pbm")` writes 8-bit P5), so the G4 stream comes from MuPDF's own encoder through the bindings that ship in the same wheel (`pymupdf.mupdf.fz_new_bitmap_from_pixmap`, `fz_compress_ccitt_fax_g4`). No new dependency. A changed image is only kept when it is smaller.
  - **The ladder** (best quality first; `features/file_tools/compress_plan.py`), shared by both of the dialog's tabs: lossless only (Best quality); 200 ppi at JPEG 85; 150/80 (Balanced); 120/70; 96/65 (Smallest file); 72/50; then scanned pages grey at 72 ppi/JPEG 50; then 1-bit at 150, 120 and 100 ppi, with the other images at 60/40, then 50/30. A 1-bit page that would be bigger than grey (a photo, a noisy scan) stays grey. Size limit compresses steps in advance, smallest first, so a limit is only offered once a step under it exists, and stops once every visible pill is settled (`limit_plan.next_step`). A big file (over 20 MB or 30 pages, with images) is first estimated from a 4-page sample compressed in memory at every step (`sampling.py`; scaled by image bytes, within 2% of the real sizes on the 110 MB scan), which decides pills only with room to spare (80% / 130%). Steps that would make the same file aren't run twice: a PDF with no image is only the lossless tidy at every step (one attempt), and on a PDF with no scanned page the grey and 1-bit steps are the colour ones. Compress skips `rewrite_images` on a PDF with no images: it rewrites resources even with no image to change (a 1,000-page text PDF came out 9 KB bigger than lossless).
  - **Measured checking time** (through the worker process): not yet measured again since the stopping rule and the sampled estimates (`limit_plan.py`); the figures belong in `docs/ARCHITECTURE.md` § "File tools" once they are. Before the stopping rule and the sampled estimates, a 110 MB, 58-page scan took 25.8 s to its first usable pill, 77 s until every card was final, and 258 s for all ten steps, holding about 330 MB of temporary files until the dialog closed.
  - **Measured cost:** the lossless save (`garbage=4`) dominates on PDFs with tens of thousands of objects (a 207-page manual with 34,000 objects: about 100 s a try; `garbage=3` still about 60 s, `garbage=1` 1 s). Left as it is: changing the lossless step changes every level's result, which is a decision of its own.
- **Make searchable:** the same built-in Tesseract and `eng.traineddata` as highlighting on scanned pages, in the same worker process, reusing its cache; the page's OCR words are inserted as invisible text (render mode 3), not merged in from `Pixmap.pdfocr_tobytes`, so the original image is kept as it is (see `docs/ARCHITECTURE.md` § "File tools").
- **Export as images:** `Page.get_pixmap(dpi=…, annots=True)` and `Pixmap.save` (PNG) / `Pixmap.tobytes("jpeg", jpg_quality=…)`.
- **Convert to PDF:** `pymupdf.open(path)` reads images, EPUB, XPS, CBZ and FB2 natively; `Document.convert_to_pdf()` and `Document.insert_pdf()` build the result. WebP is not taken: the MuPDF in 1.28.2 can't decode it ("unknown image file format").
- **Organise, combine, split (Tier 2):** `Page.set_rotation`, `Document.delete_pages`, `Document.move_page` / `select`, `Document.insert_pdf`.

Long jobs run in the worker process used for OCR (standard-library `multiprocessing`), not a thread, for the same GIL reason.

Rejected: **LibreOffice** or **Microsoft Office automation** for Office-to-PDF (hundreds of MB, or only on machines with Office); **pdf2docx** for PDF-to-Word (pulls in OpenCV, and its output is poor on complex layouts); **Ghostscript** for compression (a second large engine, and AGPL). Office-format conversion stays banned below.

## Text recognition for scanned pages: Tesseract, as built into PyMuPDF

A scanned page has no text layer, so nothing on it can be selected or matched. PyMuPDF's wheel already has Tesseract compiled into MuPDF (`Pixmap.pdfocr_tobytes`), so OCR adds no new library: the only new file is the English language data, `eng.traineddata` from `tesseract-ocr/tessdata_fast` (~4 MB, Apache-2.0), in `assets/tessdata/`, fetched by `scripts/fetch_tessdata.py`. English only. Offline, like everything else.

- **Install size:** the estimated addition is that ~4 MB file, copied into the bundle as-is; the engine is already inside PyMuPDF's DLL. Not measured from a Nuitka build — Milestone 9 measures it with the rest.
- **Runs in a worker process,** not a thread: PyMuPDF holds the GIL for the whole OCR call, which would stall every bridge call while a page is read. Standard-library `multiprocessing` (spawn), so no new dependency; Milestone 9 has to confirm the spawned worker starts in the Nuitka build.
- `tessdata_fast` over `tessdata_best` (~15 MB): for printed pages the accuracy difference is small next to the size and speed difference.
- Straightening and despeckling a scan before OCR use numpy, already a dependency (voice's audio front end). No image-processing library (OpenCV, Pillow, scikit-image) is added: a projection-profile skew search and a neighbour-count speck filter are a few lines each, and the rotation itself is done by MuPDF rendering the page turned.

Rejected:
- **Cloud OCR** (Google Vision, Azure, etc.) — paid and online; ruled out by the $0/offline constraints.
- **A separately installed Tesseract** (`pytesseract`) — a second copy of an engine PyMuPDF already ships, plus an external install for the reader.
- **EasyOCR / PaddleOCR** — deep-learning stacks of hundreds of MB, against the lightweight-install goal.

## Voice recognition: Vosk (offline)

Free, runs fully on-device, grammar-constrained against a small fixed command vocabulary — not general-purpose transcription.

- **Model: `vosk-model-en-us-0.22-lgraph`** (Apache-2.0; ~128 MB download, ~205 MB unpacked, about 420 MB of RAM in the running process). The "lgraph" variant builds its grammar at run time, which a command grammar needs, and is the step up from `vosk-model-small-en-us-0.15` (the mobile model, ~40 MB), which mis-heard real speech. The full `vosk-model-en-us-0.22` (~1.8 GB) buys open-ended transcription accuracy a command grammar doesn't use. Identity is checked, not assumed: the fetch script writes a marker naming the model and verifies `am/final.mdl` against a pinned SHA-256, and the engine refuses any other model with "The installed speech model isn't the one Lector needs." (`features/voice/model_identity.py`). An older model left in `assets/vosk_model/` is replaced by `python scripts/fetch_vosk_model.py --force`. The small model is still pinned (`--model small`), into `assets/vosk_model_small/`, for side-by-side measurement only; it is never loaded by the app or bundled.
- **Measured, not assumed.** `scripts/record_voice_testset.py` records the developer saying every phrase in the "What can I say?" list, into `tests/voice_testset/ipsit/` (gitignored; any other set, such as synthetic speech, goes in a folder of its own beside it, and the recorder counts only takes it made itself); `scripts/eval_voice.py` scores the real engine on those recordings (command accuracy, word error rate, decode time, end-of-speech-to-command latency, RAM), one line per configuration, with either pinned model (`--model lgraph|small`). Results and what each pipeline change did are in `docs/ARCHITECTURE.md` § "Voice recognition pipeline".
- **Voice activity: Silero VAD** (MIT, ~2 MB ONNX) through `onnxruntime` (MIT), only for ending the post-wake command window on silence.

Rejected alternatives and why:
- **Cloud APIs** (Whisper API, Google Speech, Azure) — cost per use, require internet, contradict the $0/offline constraints.
- **Whisper.cpp** — offline, but built for general transcription; overkill for a small fixed command set.
- **OS-native speech APIs** (Windows SAPI, macOS Speech framework) — smaller install size, but require two separate platform-specific code paths. Rejected in favor of one consistent, testable codebase given solo maintenance.

## Audio capture: sounddevice

Straightforward, cross-platform microphone input. The engine asks for 16 kHz mono 16-bit on the default input device (on Windows, PortAudio's MME host API; the OS resamples from the device's native 44.1 or 48 kHz, measured delivering 16,004 Hz). The captured bytes go to Vosk unchanged: no gain, no noise suppression (`docs/ARCHITECTURE.md` § "Voice recognition pipeline" says why). Blocks are 50 ms. With push-to-talk on, the stream stays open while a Lector window is in front, so a press starts with the half second before it, and `sounddevice` is imported (PortAudio started) at launch so any open that does happen is quick; the audio stays in memory (`docs/PRD.md` § Privacy).

## Packaging: Nuitka

Compiles Python to C; produces smaller and faster standalone binaries than PyInstaller. Chosen because install size is an explicit project goal.

## App state & settings: no database

State is limited to two kinds of data:
1. **Highlight/annotation data** — lives inside the PDF file itself as real PyMuPDF-written annotations, not in a separate store.
2. **App-level settings** — theme, save-behavior preference, voice activation mode, recent-files list (capped at 20). Stored via a local JSON settings file (no `QSettings` equivalent under pywebview — this is a straightforward substitution, not a design change). This file is the only place app-level state persists: the web view's storage does not outlive a launch (see "Serving the pages" above).

Besides those two, one disposable cache: the text OCR found on scanned pages, one JSON file per page in an `ocr` folder beside the settings file, capped at 100 MB and evicted least recently used first. It is derived data — deleting it only means a page is read again — and is kept out of the PDF on purpose, since Lector only ever writes highlights into a document (see `docs/ARCHITECTURE.md`).

A database would be unjustified complexity for this data shape — there is no multi-record relational data, no concurrent access, and no querying need beyond "read this small settings blob."

## Offline and free only

Offline and free only; every bundled model's licence must allow redistribution.

- **Nothing in the voice path uses the network at run time:** no model downloads on first launch, no update checks, no telemetry. Models are bundled at packaging time (Nuitka); the `scripts/fetch_*.py` downloaders are developer tools and are never shipped or called by the app. Vosk's own Python wrapper can download a model when it is given a name instead of a path, so the engine always passes a path.
- **How it is checked.** `tests/test_guard_rails.py` keeps network libraries out of `src/`. `tests/test_voice_offline.py` runs the real voice path (model load, every screen's grammar, push-to-talk, the markup pass) in a process where `scripts/offline_guard.py` refuses every non-loopback connection and name lookup, third-party code included. `python scripts/eval_voice.py --offline` does the same for a full accuracy run. What those can't see is native code opening sockets itself, so before a release the eval and the app are also run once with the network adapter switched off.
- **Every component and model is listed in `docs/THIRD_PARTY_LICENSES.md`** with its licence and what redistribution requires, checked at the source, in the same change that adds it.

## Explicitly banned / ruled out

- Any paid or cloud-based API, for voice recognition or anything else.
- Electron or any Chromium-bundling GUI approach.
- A PDF↔DOCX/Word conversion pipeline of any kind.
- General-purpose NLU frameworks for voice command parsing.

## Licensing

MIT for project code. The PySide6/Qt LGPL dynamic-linking requirement from the original stack no longer applies — pywebview is BSD-licensed and embeds the OS's native webview rather than a bundled framework. Verify pywebview's own license terms and any bundled JS libraries used in the frontend before release. (Not formal legal advice.)