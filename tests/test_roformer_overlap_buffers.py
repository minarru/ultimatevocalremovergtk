"""Roformer overlap-add keeps one weight per sample, not one per stem and channel."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import torch

from core.settings import Settings
from engines.mdx_c_engine import SeperateMDXC

STEMS = ["bass", "drums", "other", "vocals"]


class RoformerOverlapBufferTests(unittest.TestCase):
    def test_overlap_weight_is_shared_by_every_stem_and_channel(self) -> None:
        shapes: set[tuple[int, ...]] = set()

        def overlap_add(result: Any, counter: Any, *args: Any) -> Any:
            shapes.add(tuple(counter.shape))
            return SeperateMDXC.overlap_add(separator, result, counter, *args)

        config = SimpleNamespace(
            training=SimpleNamespace(target_instrument=None, instruments=STEMS),
            inference=SimpleNamespace(dim_t=33, batch_size=3),
            audio=SimpleNamespace(hop_length=1),
        )
        separator: Any = SimpleNamespace(
            model_display_label="test",
            is_pitch_change=False,
            device=torch.device("cpu"),
            mdx_c_configs=config,
            roformer_config=config,
            is_mdx_c_seg_def=True,
            overlap_mdx23=4,
            settings=Settings.defaults(),
            is_vocal_main_target=False,
            running_inference_console_write=lambda: None,
            running_inference_progress_bar=lambda *args: None,
            check_run_control=lambda: None,
            overlap_add=overlap_add,
        )
        gains = torch.tensor([0.1, 0.2, 0.3, 0.4]).view(1, 4, 1, 1)
        mix = np.random.default_rng(0).standard_normal((2, 200)).astype(np.float32)
        with (
            patch(
                "engines.mdx_c_engine.MDXCAcquisitionRequest.from_separator",
                return_value=SimpleNamespace(cache_key=lambda device: ("test",)),
            ),
            patch(
                "engines.mdx_c_engine.acquire_mdx_c_model",
                return_value=lambda batch: batch[:, None] * gains,
            ),
        ):
            sources = SeperateMDXC.demix_roformer(separator, mix)

        for name, gain in zip(STEMS, (0.1, 0.2, 0.3, 0.4), strict=True):
            np.testing.assert_allclose(sources[name], mix * gain, atol=1e-6)
        ((samples,),) = shapes
        self.assertGreaterEqual(samples, mix.shape[1])


if __name__ == "__main__":
    unittest.main()
