# Third-party licences

What Lector bundles or depends on for voice, under which licence, and what each
licence asks of us when we redistribute it. The rule this list exists to keep
(`docs/TECH_STACK.md` § "Offline and free only"): **every bundled component and
model is free, runs offline, and has a licence that allows redistribution.** A
new model or library is added here, with its licence checked at the source, in
the same change that adds it.

Checked on 2026-12-03 against the versions pinned in `pyproject.toml` and the
`fetch_*` scripts. Not legal advice.

## Voice

| Component | Version | Licence | Where it comes from | What redistribution requires |
|---|---|---|---|---|
| Vosk (Python package, includes `libvosk.dll` with Kaldi and OpenFst) | 0.3.45 | Apache-2.0 | PyPI `vosk` | Include the Apache-2.0 licence text and keep its notices. The wheel ships no LICENSE file, so the text must come from us (below). |
| Vosk speech model `vosk-model-en-us-0.22-lgraph` | 0.22 | Apache-2.0 | alphacephei.com/vosk/models, pinned by SHA-256 in `scripts/fetch_vosk_model.py` | Include the Apache-2.0 licence text. Attribute: "Vosk model by Alpha Cephei Inc., based on the Appen Kaldi model (github.com/Appen/UHV-OTS-Speech)". The archive ships no LICENSE file; its README names the Appen origin. |
| Silero VAD model (`silero_vad.onnx`) | 6.2.3 | MIT | the `silero-vad` wheel on PyPI, pinned in `scripts/fetch_vad_model.py` | Include the MIT copyright and licence notice ("Copyright (c) Silero Team"). The project also asks to be cited (README, "Citations"); a credit line in the app's about text covers it. |
| ONNX Runtime | 1.30.0 | MIT | PyPI `onnxruntime` | Include `onnxruntime/LICENSE` and `onnxruntime/ThirdPartyNotices.txt` from the wheel. |
| sounddevice | 0.5.6 | MIT | PyPI `sounddevice` | Include its LICENSE (in the wheel's `dist-info/licenses/`). |
| PortAudio (`libportaudio64bit.dll`, shipped inside sounddevice) | 19.7 | MIT | `_sounddevice_data/portaudio-binaries` | Include PortAudio's MIT notice. **Bundle only the plain DLL, never the `*-asio.dll` variants** in the same folder: those include Steinberg's ASIO SDK, whose licence does not allow free redistribution. Lector never sets `SD_ENABLE_ASIO`, so the plain DLL is the one that loads. |
| cffi (Vosk's binding layer) | 2.1.1 | MIT-0 | PyPI `cffi` | None required (MIT-0 asks for no attribution). |
| NumPy | 2.5.3 | BSD-3-Clause, plus bundled parts under 0BSD, MIT, Zlib, CC0-1.0 | PyPI `numpy` | Include the files in the wheel's `dist-info/licenses/`. |

Vosk's package also depends on `requests`, `srt`, `tqdm` and `websockets`
(Apache-2.0, MIT, MPL-2.0 AND MIT, BSD-3-Clause). They are imported only by
Vosk's model downloader and transcriber tool, which Lector never calls: the
engine always passes a model path, so nothing is downloaded
(`tests/test_voice_offline.py`). If the packager includes them anyway, their
licence files go in with them; MPL-2.0 (tqdm) only asks that its own files stay
under MPL and their source stays available, which shipping the unmodified wheel
satisfies.

## Not voice, listed for completeness

| Component | Licence | Note |
|---|---|---|
| Tesseract English data (`eng.traineddata`, tessdata_fast) | Apache-2.0 | Fetched by `scripts/fetch_tessdata.py`. |
| PyMuPDF | AGPL-3.0 or Artifex commercial | **Unresolved.** Must be settled before any build is shared (`CLAUDE.md`, Milestone 9). Not decided here. |
| pywebview | BSD-3-Clause | See `docs/TECH_STACK.md` § "Licensing". |

## Apache License 2.0 (Vosk, the Vosk model, Tesseract data)

The full text is at https://www.apache.org/licenses/LICENSE-2.0.txt. A build
must carry a copy of it (for example as `licenses/Apache-2.0.txt`) beside these
notices, since neither the Vosk wheel nor the model archive includes one.
