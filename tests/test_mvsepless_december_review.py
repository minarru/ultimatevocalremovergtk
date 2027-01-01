"""Reviewed December configs keep native outputs distinct from user-facing roles."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

from core.model_data import load_mdx_c_config_data
from core.model_manifest import load_model_manifest
from core.model_stem_manifest import resolve_model_stem_semantics
from core.stem_roles import StemProcessingContext, StemReviewStatus

_ROOT = Path(__file__).resolve().parents[1]
_OUTPUTS = {
    "bs_delimit_becruily": (
        ("Delimit", "effect.limiting.removed"),
        (None, "effect.limiting"),
    ),
    "mbr_karaoke30112026_gabox": (
        (None, "vocal.lead"),
        ("other", "mix.instrumental_with_backing_vocals"),
    ),
    "mbr_karaoke06122026_gabox": (
        (None, "vocal.lead"),
        ("other", "mix.instrumental_with_backing_vocals"),
    ),
    "mbr_karaoke_invert_hy_gabox_aufr33": (
        (None, "vocal.lead"),
        ("other", "mix.instrumental_with_backing_vocals"),
    ),
    "bs_piano_guitar_becruily": (
        ("piano", "instrument.piano"),
        ("guitar", "instrument.guitar"),
        ("other", "residual.other"),
    ),
}
_INVERT_KARAOKE = (
    "mbr_karaoke30112026_gabox",
    "mbr_karaoke06122026_gabox",
    "mbr_karaoke_invert_hy_gabox_aufr33",
)


class DecemberMvseplessReviewTests(unittest.TestCase):
    def test_configs_and_routes_match_reviewed_outputs(self) -> None:
        registry = load_model_manifest()
        for basename, expected in _OUTPUTS.items():
            with self.subTest(model=basename):
                model_id = f"mdx:{basename}"
                record = registry.models[model_id]
                config_name = f"{basename}_config.yaml"
                config_path = _ROOT / "models/MDX_Net_Models/model_data/mdx_c_configs" / config_name
                data = config_path.read_bytes()
                config = load_mdx_c_config_data(data)
                evidence = record.config_evidence[config_name]
                self.assertEqual(evidence.content_sha256, hashlib.sha256(data).hexdigest())
                self.assertEqual(
                    evidence.training_instruments, tuple(config["training"]["instruments"])
                )
                self.assertEqual(
                    evidence.target_instrument, config["training"].get("target_instrument")
                )
                native = tuple(key for key, _role in expected if key is not None)
                self.assertEqual(config["model"]["num_stems"], len(native))
                semantics = resolve_model_stem_semantics(
                    model_id, native_stems=native, registry=registry.stems
                )
                self.assertEqual(semantics.status, StemReviewStatus.REVIEWED)
                self.assertEqual(
                    tuple(
                        (out.native.raw if out.native else None, str(out.role))
                        for out in semantics.outputs
                    ),
                    expected,
                )

    def test_invert_karaoke_routes_native_other_to_backing_in_vocal_split(self) -> None:
        registry = load_model_manifest()
        for basename in _INVERT_KARAOKE:
            with self.subTest(model=basename):
                semantics = resolve_model_stem_semantics(
                    f"mdx:{basename}",
                    native_stems=("other",),
                    context=StemProcessingContext.VOCAL_SPLIT,
                    registry=registry.stems,
                )
                self.assertEqual(semantics.status, StemReviewStatus.REVIEWED)
                primary = next(out for out in semantics.outputs if out.logical_primary)
                self.assertEqual(str(primary.role), "vocal.backing")
                self.assertEqual(primary.native.raw if primary.native else None, "other")

    def test_limiting_roles_pair_as_removed_effect(self) -> None:
        registry = load_model_manifest()
        roles = registry.stems.roles
        self.assertIn("effect.limiting", {str(role) for role in roles})
        self.assertIn("effect.limiting.removed", {str(role) for role in roles})


if __name__ == "__main__":
    unittest.main()
