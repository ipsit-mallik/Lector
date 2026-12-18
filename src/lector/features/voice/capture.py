"""The microphone: one capture stream, a short pre-roll and a release tail.

`engine.py` used to open a stream when the push-to-talk key went down and
stop it when the key came up. Measured on the developer's laptop (CHANGELOG,
"speech start and end cut off"), that cost both ends of an utterance:

* **Start.** The first sample was captured 70-80 ms after the key press
  reached Python (stream open, then the device's own start-up), and the first
  press of a session waited a further 0.3-1 s for PortAudio to initialise. A
  word begun as the key went down lost its first consonant.
* **End.** `stream.stop()` discards the partly filled block, so the last
  sample kept was 34-124 ms *before* the key-up. Final syllables
  ("nine-teen", "fit wid-th") were cut.

So the stream lives here and can be kept open while nothing is being
recognized ("standby", `engine.VoiceEngine.set_standby`). While it is open,
the last `PRE_ROLL_SECONDS` of audio sit in a ring in memory, and a
push-to-talk hold starts with them, so the word begun as the key went down is
whole. On release the engine waits for `RELEASE_TAIL_SECONDS` more audio
(`wait_for_tail`) before closing the session.

The ring is memory only. Nothing here writes audio anywhere, and closing the
stream empties the ring, so no audio from before the stream was last opened
can reach a recognizer. This module only captures. Whether the stream should
be open is `engine.py`'s decision.
"""
from __future__ import annotations

import collections
import logging
import math
import queue
import threading
import time

log = logging.getLogger(__name__)

# How much audio from before a key press a push-to-talk hold starts with. Half
# a second covers a word begun as the key went down, with room to spare for a
# key pressed slightly after speaking started, and costs 16 KB of memory.
PRE_ROLL_SECONDS = 0.5
# How long a hold keeps capturing after the key comes up: the decay of the
# last syllable, which the reader is still producing when they let go.
RELEASE_TAIL_SECONDS = 0.25
# How much longer than the tail itself to wait for it before giving up (a
# device that stopped delivering, say). Bounds how long a release can block.
TAIL_TIMEOUT_SLACK_SECONDS = 0.3
TAIL_POLL_SECONDS = 0.01
# How long an open stream may go without delivering a block before it counts
# as dead: blocks come every 50 ms, so a second of nothing is a device that
# went away (unplugged, a headset switched off), which under MME can leave the
# stream "active" while it delivers nothing. `open()` replaces such a stream.
STALE_STREAM_SECONDS = 1.0


class Microphone:
    """One `sounddevice.RawInputStream` (16-bit mono), a pre-roll ring, and
    at most one *sink*: the queue the current listening session reads.

    Thread model: `_on_audio` runs on PortAudio's thread. Everything else is
    called by `engine.py` with its own lock held. `_lock` here only covers
    what the callback shares with those calls (the ring, the sink, the
    delivered count).
    """

    def __init__(self, sample_rate: int, block_size: int, channels: int = 1,
                 pre_roll_seconds: float = PRE_ROLL_SECONDS):
        self._sample_rate = sample_rate
        self._block_size = block_size
        self._channels = channels
        self._lock = threading.Lock()
        self._stream = None
        # (block number, block): numbered so `attach` can leave out what a
        # command already used (`mark_spent`).
        self._ring: collections.deque[tuple[int, bytes]] = collections.deque(
            maxlen=max(1, math.ceil(pre_roll_seconds * sample_rate / block_size))
        )
        self._sink: queue.Queue | None = None
        # Samples delivered since the stream was opened; what `wait_for_tail`
        # counts against.
        self._delivered = 0
        # Blocks delivered since the stream was opened, and how many of them a
        # command has already used: the pre-roll starts after those.
        self._blocks = 0
        self._spent = 0
        # When the stream last delivered (or was opened): how `open()` tells
        # a stream that went quiet because its device went away.
        self._last_delivery = time.monotonic()

    @property
    def is_open(self) -> bool:
        return self._stream is not None

    def open(self) -> None:
        """Open and start the stream unless one is running already. A stream
        that stopped, or stopped delivering (`STALE_STREAM_SECONDS`), is
        replaced: its device went away, and keeping it would leave every
        later session silent. The current sink, if any, is kept across that.
        Raises whatever the audio library raises: the caller decides whether
        that is worth telling the reader about."""
        if self._stream is not None:
            if self._is_running():
                return
            log.warning("The microphone stopped delivering audio; opening it again")
            self._drop_stream()
        import sounddevice

        stream = sounddevice.RawInputStream(
            samplerate=self._sample_rate,
            blocksize=self._block_size,
            dtype="int16",
            channels=self._channels,
            callback=self._on_audio,
        )
        # Set before start(): a stand-in stream (the tests, the eval) may
        # deliver its audio from inside start().
        self._stream = stream
        self._last_delivery = time.monotonic()
        try:
            stream.start()
        except Exception:
            self._stream = None
            _close_quietly(stream)
            raise

    def close(self) -> None:
        """Stop the stream and forget the audio it held."""
        self._drop_stream()
        with self._lock:
            self._sink = None

    def _is_running(self) -> bool:
        if not getattr(self._stream, "active", False):
            return False
        with self._lock:
            return time.monotonic() - self._last_delivery < STALE_STREAM_SECONDS

    def _drop_stream(self) -> None:
        """Stop and close the stream and empty the ring, keeping the sink."""
        stream, self._stream = self._stream, None
        with self._lock:
            self._ring.clear()
            self._delivered = 0
            self._blocks = 0
            self._spent = 0
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                # Already stopping; a device that went away first is expected.
                log.debug("Stopping the microphone stream failed", exc_info=True)
            _close_quietly(stream)

    def attach(self, sink: queue.Queue, pre_roll: bool) -> None:
        """Send every block from now on to `sink`, preceded by the pre-roll
        when `pre_roll` is set: the ring's blocks that no command has used
        yet (`mark_spent`). Atomic with the callback, so no block is lost or
        repeated between the two."""
        with self._lock:
            if pre_roll:
                for number, block in self._ring:
                    if number >= self._spent:
                        sink.put(block)
            self._sink = sink

    def detach(self) -> None:
        with self._lock:
            self._sink = None

    def mark_spent(self) -> None:
        """Everything delivered so far belonged to a command: a later
        `attach` leaves it out of the pre-roll. Without this, a key pressed
        again within `PRE_ROLL_SECONDS` started with the end of the previous
        command ("page next page"). Audio only the wake listener heard is not
        spent: a key pressed mid-sentence still wants it."""
        with self._lock:
            self._spent = self._blocks

    def wait_for_tail(self, seconds: float, cut: threading.Event | None = None) -> None:
        """Block until `seconds` more audio has been delivered, a little
        longer than that has passed, or `cut` is set (a new key press, which
        starts the next hold now). Returns at once for a stream that is not
        running: a stand-in stream delivers all its audio from start(), so
        it has no more to wait for."""
        if seconds <= 0 or not getattr(self._stream, "active", False):
            return
        cut = cut or threading.Event()
        with self._lock:
            target = self._delivered + int(seconds * self._sample_rate)
        deadline = time.monotonic() + seconds + TAIL_TIMEOUT_SLACK_SECONDS
        while time.monotonic() < deadline:
            with self._lock:
                if self._delivered >= target:
                    return
            if cut.wait(TAIL_POLL_SECONDS):
                return
        log.debug("The microphone stopped delivering during the release tail")

    def _on_audio(self, indata, frames, time_info, status) -> None:
        """PortAudio's callback: no work beyond keeping and handing off the
        bytes."""
        block = bytes(indata)
        with self._lock:
            self._ring.append((self._blocks, block))
            self._blocks += 1
            self._delivered += len(block) // 2
            self._last_delivery = time.monotonic()
            if self._sink is not None:
                self._sink.put(block)


class AudioHistory:
    """The last `seconds` of audio fed to one recognizer, numbered from that
    recognizer's first sample, which is how Vosk times its words. The wake
    listener uses it to play what followed "Hey Lector" into the command
    recognizer. Memory only, like the pre-roll ring."""

    def __init__(self, sample_rate: int, seconds: float):
        self._sample_rate = sample_rate
        self._keep = int(seconds * sample_rate)
        self._blocks: collections.deque[tuple[int, bytes]] = collections.deque()
        self._fed = 0

    def clear(self) -> None:
        """Start again from sample zero: the recognizer is being replaced."""
        self._blocks.clear()
        self._fed = 0

    def add(self, block: bytes) -> None:
        self._blocks.append((self._fed, block))
        self._fed += len(block) // 2
        oldest = self._fed - self._keep
        while self._blocks and self._blocks[0][0] + len(self._blocks[0][1]) // 2 <= oldest:
            self._blocks.popleft()

    def since(self, seconds: float | None) -> bytes:
        """The audio from `seconds` onwards; from the oldest sample still
        kept if that is later; nothing when the time is unknown."""
        if seconds is None:
            return b""
        first = int(seconds * self._sample_rate)
        out = bytearray()
        for start, block in self._blocks:
            if start + len(block) // 2 <= first:
                continue
            out += block[max(0, first - start) * 2:]
        return bytes(out)


def _close_quietly(stream) -> None:
    try:
        stream.close()
    except Exception:
        log.debug("Closing the microphone stream failed", exc_info=True)
