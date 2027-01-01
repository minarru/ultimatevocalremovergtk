"""Copies installed under a filename upstream renamed link to the renamed row."""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from bundled.constants import MDX_ARCH_TYPE
from core import paths
from core.catalog_dedupe import find_catalogue_duplicates, rehosted_checkpoint_aliases
from core.catalogue_coordinator import _checkpoint_alias_index
from core.checkpoint_identities import load_checkpoint_identities, parse_checkpoint_identities
from core.downloads import DownloadManager
from core.model_manifest import load_model_manifest

_HF = "https://huggingface.co/owner/repo/resolve/main/"
_RENAMED = {"Model by Someone": {"new.ckpt": f"{_HF}new.ckpt"}}


def _identities() -> Any:
    rehosts = {f"{_HF}old.ckpt": {"checkpoint": "new.ckpt", "evidence": "same SHA-256"}}
    return patch(
        "core.checkpoint_identities.load_checkpoint_identities",
        return_value=parse_checkpoint_identities(
            {"schema_version": 1, "content_ids": {}, "rehosts": rehosts, "withdrawn": {}}
        ),
    )


class RenamedCheckpointAliasTests(unittest.TestCase):
    def test_old_filename_links_to_the_renamed_row(self) -> None:
        with _identities():
            kept, duplicates = find_catalogue_duplicates(_RENAMED)
            index = _checkpoint_alias_index(_RENAMED, duplicates, kept)
        self.assertEqual(index, {"old.ckpt": "Model by Someone"})

    def test_row_still_listed_under_the_old_name_is_not_an_alias(self) -> None:
        # A saved pre-rename catalogue: the row matches its file exactly.
        catalogue = {"Model by Someone": {"old.ckpt": f"{_HF}old.ckpt?download=true"}}
        with _identities():
            kept, _duplicates = find_catalogue_duplicates(catalogue)
            self.assertEqual(rehosted_checkpoint_aliases(catalogue, kept), {})
        self.assertEqual(kept, catalogue)

    def test_missing_renamed_row_gives_no_alias(self) -> None:
        with _identities():
            self.assertEqual(rehosted_checkpoint_aliases({}, {}), {})

    def test_installed_old_copy_is_not_offered_for_download_again(self) -> None:
        manager = DownloadManager()
        manager.mdx_download_list = dict(_RENAMED)
        manager.catalogue_meta = {}
        snapshot = SimpleNamespace(checkpoint_aliases={"mdx": {"old.ckpt": "Model by Someone"}})
        with (
            TemporaryDirectory() as directory,
            patch.object(paths, "MDX_MODELS_DIR", directory),
            patch.object(DownloadManager, "latest_snapshot", snapshot),
        ):
            self.assertIn(
                "Model by Someone", manager.available_downloads(MDX_ARCH_TYPE)[MDX_ARCH_TYPE]
            )
            Path(directory, "old.ckpt").touch()
            self.assertNotIn(
                "Model by Someone", manager.available_downloads(MDX_ARCH_TYPE)[MDX_ARCH_TYPE]
            )


class BundledRenameTests(unittest.TestCase):
    def test_every_retired_zftrubo_record_has_a_reviewed_target(self) -> None:
        models = load_model_manifest().models
        rehosts = {
            url.rsplit("/", 1)[-1]: checkpoint
            for url, checkpoint in load_checkpoint_identities().rehosts.items()
        }
        current = {
            record.catalogue_evidence.primary_artifact
            for record in models.values()
            if record.lifecycle == "current"
        }
        old_ids = [model_id for model_id in models if model_id.endswith("_zftrubo")]
        self.assertEqual(len(old_ids), 4)
        for model_id in old_ids:
            with self.subTest(model=model_id):
                record = models[model_id]
                self.assertEqual(record.lifecycle, "retired")
                target = rehosts[record.catalogue_evidence.primary_artifact]
                self.assertIn(target, current)

    def test_renamed_records_keep_the_reviewed_routes(self) -> None:
        stems = load_model_manifest().stems.models
        for basename in (
            "scnet_masked_small_4stem",
            "scnet_masked_xl_ihf_4stem",
            "scnet_tran_4stem",
        ):
            with self.subTest(model=basename):
                old, new = (stems[f"mdx:{basename}_{author}"] for author in ("zftrubo", "zfturbo"))
                self.assertEqual(new.native_signature, old.native_signature)
                self.assertEqual(new.contexts, old.contexts)


if __name__ == "__main__":
    unittest.main()
