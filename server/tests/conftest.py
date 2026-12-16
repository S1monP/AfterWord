"""Shared pytest fixtures.

These fixtures create a fresh data directory and a Flask app for each
test, so tests are isolated and can run in any order.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

# Make the project root importable.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config as config_mod  # noqa: E402
from app import create_app  # noqa: E402
from services import llm as _llm  # noqa: E402

# AI-call retries (llm.RETRY_DELAYS) happen without waiting in tests.
_llm._sleep = lambda _seconds: None


class StubAI(_llm.LLMProvider):
    """A working AI with fixed answers, for tests about what happens
    around the AI (queue, sweep, uploads). The test config has no keys,
    so without it recordings wait for one."""

    name = "stub-ai"

    def transcribe(self, audio_path):
        return "[00:00] Speaker 1: hello"

    def classify(self, transcript):
        return _llm.Classification(kind="other", confidence=0.5)

    def summarize(self, transcript, kind=None):
        return _llm.Summary(text="A summary.", key_points=[])

    def extract(self, transcript, kind, recorded_at=None):
        return []

    def suggest_title(self, transcript):
        return ""


# Real ffmpeg when the host has one (uploads are transcoded to AAC at
# ingest now, so upload/stitch tests need it); a dummy path otherwise,
# with skipUnless(HAS_FFMPEG) guarding the tests that require it.
FFMPEG_PATH = shutil.which("ffmpeg") or "ffmpeg-nonexistent-test-binary"
HAS_FFMPEG = shutil.which("ffmpeg") is not None


def make_wav_bytes(sample_rate: int, channels: int, bits_per_sample: int, payload: bytes) -> bytes:
    """Raw PCM ``payload`` in a canonical 44-byte WAV header."""
    import struct

    block_align = channels * (bits_per_sample // 8)
    header = b"RIFF" + struct.pack("<I", 36 + len(payload)) + b"WAVEfmt "
    header += struct.pack(
        "<IHHIIHH",
        16,
        1,
        channels,
        sample_rate,
        sample_rate * block_align,
        block_align,
        bits_per_sample,
    )
    return header + b"data" + struct.pack("<I", len(payload)) + payload


def skip_without_ffmpeg(test_item):
    """Skip decorator for tests that need a real ffmpeg binary."""
    return unittest.skipUnless(HAS_FFMPEG, "ffmpeg not available")(test_item)


class LRTestCase(unittest.TestCase):
    """Base test case: each test gets its own temp data dir + Flask app."""

    def setUp(self) -> None:
        self._tmpdir = Path(tempfile.mkdtemp(prefix="afterword-test-"))
        self._cfg = config_mod.Config(
            data_dir=self._tmpdir,
            host="127.0.0.1",
            port=0,
            transcription_api_key="",
            text_api_key="",
            ffmpeg_path=FFMPEG_PATH,
            max_upload_bytes=10 * 1024 * 1024,
        )
        self.app = create_app(self._cfg)
        # Run upload pipelines synchronously in tests so assertions
        # on the post-upload status are deterministic. (Production
        # runs them in a background thread.)
        self.app.config["AFTERWORD_PIPELINE_BACKGROUND"] = False
        # No calendar fetching from the network in tests, and no
        # scheduled backups.
        self.app.config["AFTERWORD_SUBSCRIPTION_SYNC"] = False
        self.app.config["AFTERWORD_BACKUPS"] = False
        self.app.config["AFTERWORD_BACKFILL"] = False
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        # Stop this app's background threads (worker, ticker, schedulers);
        # otherwise they outlive the test and its temp folder.
        from web.pipeline import stop_all_background

        stop_all_background()
        # Release any per-thread SQLite handles by dropping the app.
        try:
            self.app.config["AFTERWORD_STORAGE"]._tls.conn.close()  # type: ignore[attr-defined]
        except Exception:
            pass
        # Best-effort cleanup. On Windows, WAL files may still be locked
        # briefly; ignore failures.
        for _attempt in range(3):
            try:
                shutil.rmtree(self._tmpdir)
                break
            except OSError:
                import time

                time.sleep(0.05)

    # --- helpers ---------------------------------------------------------

    def use_stub_ai(self) -> None:
        """Process recordings with :class:`StubAI` instead of waiting
        for an API key."""
        self.app.config["AFTERWORD_LLM_PROVIDERS"] = {"transcript": StubAI(), "text": StubAI()}

    def make_wav(self, payload: bytes = b"\x00\x00\x00\x00" * 64) -> bytes:
        return make_wav_bytes(22050, 1, 32, payload)

    def make_aac_bytes(self, seconds: float = 1.0) -> bytes:
        """Real ADTS AAC produced from a tiny WAV via ffmpeg.

        Requires ffmpeg (skipWithoutFFmpeg the calling test).
        """
        from services import transcode as tx

        wav = make_wav_bytes(
            22050,
            1,
            32,
            bytes(int(seconds * 22050 * 4)),
        )
        src = self._tmpdir / "gen.wav"
        src.write_bytes(wav)
        dst = self._tmpdir / "gen.aac"
        tx.transcode_to_aac(src, dst, ffmpeg_path=self._cfg.ffmpeg_path)
        data = dst.read_bytes()
        # Sanity: it must sniff as AAC.
        assert tx.sniff_format(dst).kind == "aac"
        return data
