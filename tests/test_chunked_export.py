"""Long-file chunking must produce what an unchunked run produces."""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import soundfile as sf

from core.audio_chunking import join_chunk_stems, slice_mix
from core.run_hooks import _EnsembleRunHooks, _SingleRunHooks
from core.settings import Settings
from core.stem_levels import StemLevelStats
from core.types import SaveFormat
from core.types.settings_enums import WavType

SR = 44100


def _mix(seconds: float, *, loud_from: float | None = None) -> np.ndarray:
    count = int(seconds * SR)
    t = np.arange(count) / SR
    wave = 0.2 * np.sin(2 * np.pi * 220 * t)
    if loud_from is not None:
        wave[int(loud_from * SR) :] *= 10.0
    return np.stack([wave, 0.5 * wave]).astype(np.float32)


class JoinChunkStemsTests(unittest.TestCase):
    def test_engine_shaped_chunks_rebuild_the_whole_track(self) -> None:
        mix = _mix(5)
        chunks = slice_mix(mix, chunk_seconds=2, overlap_seconds=0.25)
        joined = join_chunk_stems([part.T for _s, _e, part in chunks], chunks)
        self.assertEqual(joined.shape, mix.T.shape)
        np.testing.assert_allclose(joined, mix.T, atol=1e-6)

    def test_a_stem_shorter_than_its_chunk_does_not_shift_later_audio(self) -> None:
        """VR stems end up to one hop early; later chunks must stay on the timeline."""
        mix = _mix(5)
        chunks = slice_mix(mix, chunk_seconds=2, overlap_seconds=0.25)
        joined = join_chunk_stems([part.T[:-336] for _s, _e, part in chunks], chunks)
        self.assertEqual(joined.shape, mix.T.shape)
        np.testing.assert_allclose(joined[: -SR // 4], mix.T[: -SR // 4], atol=0.01)


def _state(chunks: Any, scratch: dict[str, Any], console: list[str]) -> Any:
    return SimpleNamespace(
        chunked=True,
        chunks=chunks,
        scratch=scratch,
        callbacks=SimpleNamespace(console=console.append, report_phase=lambda _phase: None),
    )


class ChunkedSingleRunTests(unittest.TestCase):
    def _export(
        self, mix: np.ndarray, settings: Settings, levels: list[StemLevelStats | None], scale: float
    ) -> tuple[np.ndarray, list[str]]:
        chunks = slice_mix(mix, chunk_seconds=2, overlap_seconds=0.25)
        console: list[str] = []
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "song (Vocals).wav")
            state = _state(chunks, {"stem_parts": {}, "stem_paths": {}}, console)
            hooks = _SingleRunHooks(folder, 0.0)
            for (_s, _e, part), stats in zip(chunks, levels, strict=True):
                runner = SimpleNamespace(settings=settings, _last_stem_levels=stats)
                hooks.after_chunk(
                    runner, state, None, {"Vocals": part.T * scale}, {"Vocals": path}, True
                )
            hooks.after_model(SimpleNamespace(settings=settings), state, None)
            data, _rate = sf.read(path, dtype="float32")
        return data, console

    def _settings(self, wav_type: WavType) -> Settings:
        settings = Settings.defaults()
        settings.process.save_format = SaveFormat.WAV
        settings.process.wav_type = wav_type
        return settings

    def test_export_has_the_full_duration(self) -> None:
        mix = _mix(5)
        data, _console = self._export(mix, self._settings(WavType.FLOAT_32), [None] * 3, 1.0)
        self.assertEqual(data.shape, mix.T.shape)

    def test_clipping_is_prevented_with_one_gain_for_the_track(self) -> None:
        mix = _mix(5, loud_from=3)
        settings = self._settings(WavType.PCM_24)
        settings.process.prevent_export_clipping = True
        data, _console = self._export(mix, settings, [None] * 3, 1.0)
        gain = 1.0 / float(np.abs(mix).max())
        np.testing.assert_allclose(data, mix.T * gain, atol=1e-4)

    def test_mix_level_is_matched_with_one_gain_for_the_track(self) -> None:
        mix = _mix(5, loud_from=3)
        levels = []
        for _s, _e, part in slice_mix(mix, chunk_seconds=2, overlap_seconds=0.25):
            stems = {"a": part * 0.2, "b": part * 0.2}
            levels.append(StemLevelStats.measure(stems, part, match_mix=True, prevent=False))
        data, console = self._export(mix, self._settings(WavType.FLOAT_32), levels, 0.2)
        np.testing.assert_allclose(data, mix.T * 0.5, atol=1e-4)
        self.assertTrue(any("Matched stem levels" in line for line in console))


class StemLevelStatsTests(unittest.TestCase):
    def test_chunk_measurements_combine_to_the_whole_track_gain(self) -> None:
        rng = np.random.default_rng(1)
        mix = rng.standard_normal((2, 4000)).astype(np.float32)
        stems = {"a": mix * 0.3, "b": mix * 0.4}
        whole = StemLevelStats.measure(stems, mix, match_mix=True, prevent=True)
        left = StemLevelStats.measure(
            {k: v[:, :1500] for k, v in stems.items()}, mix[:, :1500], match_mix=True, prevent=True
        )
        right = StemLevelStats.measure(
            {k: v[:, 1500:] for k, v in stems.items()}, mix[:, 1500:], match_mix=True, prevent=True
        )
        self.assertAlmostEqual(left.merged(right).resolve()[0], whole.resolve()[0], places=6)


class ChunkCaptureTests(unittest.TestCase):
    def test_deverbed_outputs_are_kept_beside_the_vocal(self) -> None:
        from engines.stem_writer import _save_with_message

        sep: Any = SimpleNamespace(
            process_data=SimpleNamespace(report_phase=lambda _phase: None),
            capture_stems_only=True,
            is_ensemble_mode=False,
            is_vocal_split_model=False,
            is_deverb_vocals=True,
            deverb_vocal_opt="Vocals",
            device="cpu",
            DEVERBER_MODEL="unused",
            settings=None,
            deverb_progress_callback=lambda: None,
            check_run_control=lambda: None,
            write_to_console=lambda *_a, **_k: None,
        )
        vocal = np.full((8, 2), 3.0, dtype=np.float32)
        dry, wet = vocal / 3, vocal / 1.5
        with patch("engines.stem_writer.vr_denoiser", return_value=(dry, wet)):
            _save_with_message(
                sep,
                "/x/song (Vocals).wav",
                "Vocals",
                vocal,
                samplerate=SR,
                buffer_stem_name="Vocals",
                is_not_ensemble=True,
            )
        by_path = {
            os.path.basename(path): float(sep._ensemble_stem_buffers[key][0, 0])
            for key, path in sep._ensemble_stem_paths.items()
        }
        self.assertEqual(
            by_path,
            {
                "song (Vocals).wav": 3.0,
                "song (Vocals)_deverbed.wav": 1.0,
                "song (Vocals)_reverb_only.wav": 2.0,
            },
        )

    def test_splitter_outputs_reach_the_captured_model(self) -> None:
        from engines.orchestration import process_chain_model

        splitter = SimpleNamespace(
            _ensemble_stem_buffers={"Lead_Vocals": np.ones((4, 2))},
            _ensemble_stem_paths={"Lead_Vocals": "/x/song (Lead Vocals).wav"},
        )
        parent = SimpleNamespace(
            _ensemble_stem_buffers={"Lead_Vocals": np.zeros((4, 2))},
            _ensemble_stem_paths={"Lead_Vocals": "/x/own.wav"},
        )
        process_data = SimpleNamespace(process_iteration=lambda: None, capture_stems_only=True)
        with (
            patch("engines.orchestration.separator_factory.build_seperator", return_value=splitter),
            patch("engines.orchestration._run_seperator", return_value={}),
        ):
            process_chain_model(
                SimpleNamespace(bv_model_rebalance=0),  # type: ignore[arg-type]
                process_data,
                vocal_stem_path=None,
                master_vocal_source=np.ones((4, 2)),
                capture_into=parent,
            )
        self.assertEqual(
            sorted(parent._ensemble_stem_paths.values()),
            ["/x/own.wav", "/x/song (Lead Vocals).wav"],
        )
        self.assertEqual(set(parent._ensemble_stem_paths), set(parent._ensemble_stem_buffers))

    def test_levels_are_measured_not_applied_while_capturing(self) -> None:
        from engines.base import SeperateAttributes

        sep: Any = SimpleNamespace(
            capture_stems_only=True,
            is_match_mix_level=True,
            is_prevent_export_clipping=True,
            save_format="FLAC",
            wav_type_set="PCM_16",
            write_to_console=lambda *_a, **_k: None,
        )
        part = np.full((2, 16), 2.0, dtype=np.float32)
        sources = {"a": part, "b": part}
        SeperateAttributes.apply_export_stem_levels(sep, sources, part)
        self.assertIs(sources["a"], part)
        self.assertAlmostEqual(sep._deferred_stem_levels.resolve()[0], 0.5)


class ChunkedEnsembleTests(unittest.TestCase):
    def test_member_arrays_cover_the_whole_track(self) -> None:
        mix = _mix(5)
        chunks = slice_mix(mix, chunk_seconds=2, overlap_seconds=0.25)
        stem = SimpleNamespace(group_key=("reviewed", "x"))
        scratch: dict[str, Any] = {
            "member_stem_parts": {"stem": None},
            "ensemble_stem_arrays": {},
            "ensemble_stem_paths": {},
            "member_paths": {},
            "audio_file_base": "song",
            "model_label": "Model",
        }

        class _Key:
            group_key = stem.group_key

        scratch["member_stem_parts"] = {_Key(): [part.T for _s, _e, part in chunks]}
        hooks = object.__new__(_EnsembleRunHooks)
        hooks.ensemble = SimpleNamespace(remember_member=lambda *_a, **_k: None)  # type: ignore[assignment]
        runner = SimpleNamespace(settings=Settings.defaults(), _ensemble_salvage_members=[])
        hooks.after_model(runner, _state(chunks, scratch, []), SimpleNamespace())
        (joined,) = scratch["ensemble_stem_arrays"][stem.group_key]
        self.assertEqual(joined.shape, mix.T.shape)


if __name__ == "__main__":
    unittest.main()
