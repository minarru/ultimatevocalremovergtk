"""Short clips and silence must not break inference."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import torch

from engines.demucs_engine import SeperateDemucs
from engines.vr import SeperateVR

BINS = 9


class _HalfMask:
    offset = 4

    def eval(self) -> None:
        return None

    def predict_mask(self, batch: torch.Tensor) -> torch.Tensor:
        return torch.full((batch.shape[0], 2, BINS, batch.shape[3] - 2 * self.offset), 0.25)


def _vr(batch_size: int, *, tta: bool, ticks: list[float]) -> Any:
    return SimpleNamespace(
        model_display_label="stub",
        model_run=_HalfMask(),
        batch_size=batch_size,
        is_tta=tta,
        window_size=16,
        settings=None,
        primary_stem="Vocals",
        is_post_process=False,
        progress_value=0,
        check_run_control=lambda: None,
        set_progress_bar=lambda step, extra=0.0: ticks.append(step + extra),
    )


def _spec(frames: int) -> np.ndarray:
    rng = np.random.default_rng(0)
    shape = (2, BINS, frames)
    return (rng.standard_normal(shape) + 1j * rng.standard_normal(shape)).astype(np.complex64)


_AGGRESSIVENESS = {"value": 0, "split_bin": 4, "aggr_correction": None}


class VRShortClipTests(unittest.TestCase):
    def test_progress_ends_at_the_inference_ceiling_for_any_batch_size(self) -> None:
        for batch_size in (1, 3, 8, 64):
            for tta in (False, True):
                with self.subTest(batch_size=batch_size, tta=tta):
                    ticks: list[float] = []
                    sep = _vr(batch_size, tta=tta, ticks=ticks)
                    SeperateVR.inference_vr(sep, _spec(40), "cpu", _AGGRESSIVENESS)
                    self.assertEqual(ticks, sorted(ticks))
                    self.assertAlmostEqual(ticks[-1], 0.9)

    def test_stems_split_the_mixture_by_the_mask(self) -> None:
        spec = _spec(40)
        primary, secondary = SeperateVR.inference_vr(
            _vr(4, tta=False, ticks=[]), spec, "cpu", _AGGRESSIVENESS
        )
        self.assertEqual(primary.dtype, np.complex64)
        np.testing.assert_allclose(primary, spec * 0.25, atol=1e-5)
        np.testing.assert_allclose(secondary, spec * 0.75, atol=1e-5)


class DemucsSilenceTests(unittest.TestCase):
    def _demix(self, mix: np.ndarray) -> np.ndarray:
        sep: Any = SimpleNamespace(
            model_display_label="stub",
            is_pitch_change=False,
            device="cpu",
            demucs_version="v4",
            demucs=None,
            shifts=0,
            is_split_mode=True,
            overlap=0.25,
            check_run_control=lambda: None,
            set_progress_bar=None,
        )
        with patch(
            "engines.demucs_engine.apply_model",
            side_effect=lambda _model, mix, *_a, **_k: mix[:, None].repeat(1, 4, 1, 1),
        ):
            return SeperateDemucs.demix_demucs(sep, mix)

    def test_silence_stays_silent(self) -> None:
        sources = self._demix(np.zeros((2, 64), dtype=np.float32))
        np.testing.assert_array_equal(sources, np.zeros((4, 2, 64)))

    def test_audio_with_a_silent_mono_sum_is_kept(self) -> None:
        wave = np.linspace(-1, 1, 64, dtype=np.float32)
        mix = np.stack([wave, -wave])
        np.testing.assert_allclose(self._demix(mix)[2], mix, atol=1e-6)


if __name__ == "__main__":
    unittest.main()
