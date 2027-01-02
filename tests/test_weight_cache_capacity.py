"""A batch run keeps every model it cycles through cached, memory permitting."""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from core.job_runner import collect_run_model_paths
from engines.model_weight_cache import (
    DEFAULT_MAX_ENTRIES,
    ModelWeightCache,
    run_cache_capacity,
)


def _loads(cache: ModelWeightCache, models: int, files: int) -> int:
    loads = 0
    for _file in range(files):
        for model in range(models):
            key = ("vr", (str(model), 0, 0), "cpu", ())
            if cache.get(key) is None:
                loads += 1
                cache.put(key, module=mock.MagicMock())
    return loads


class CapacityTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = []
        for index in range(6):
            path = os.path.join(folder.name, f"{index}.ckpt")
            with open(path, "wb") as handle:
                handle.write(b"x" * 100)
            self.paths.append(path)

    def test_each_model_loads_once_for_a_batch(self) -> None:
        cache = ModelWeightCache()
        cache.set_capacity(run_cache_capacity(self.paths, input_count=10, available_bytes=10_000))
        self.assertEqual(_loads(cache, models=6, files=10), 6)

    def test_single_input_keeps_the_default(self) -> None:
        capacity = run_cache_capacity(self.paths, input_count=1, available_bytes=10_000)
        self.assertEqual(capacity, DEFAULT_MAX_ENTRIES)

    def test_models_that_would_crowd_memory_keep_the_default(self) -> None:
        for available in (1_000, None):
            with self.subTest(available=available):
                capacity = run_cache_capacity(self.paths, input_count=10, available_bytes=available)
                self.assertEqual(capacity, DEFAULT_MAX_ENTRIES)

    def test_small_runs_never_shrink_the_cache(self) -> None:
        capacity = run_cache_capacity(self.paths[:2], input_count=10, available_bytes=10_000)
        self.assertEqual(capacity, DEFAULT_MAX_ENTRIES)

    def test_bag_configs_count_the_weights_beside_them(self) -> None:
        bag = os.path.join(os.path.dirname(self.paths[0]), "bag.yaml")
        with open(bag, "w", encoding="utf-8") as handle:
            handle.write("models: ['abc']\n")
        with open(os.path.join(os.path.dirname(bag), "abc-123.th"), "wb") as handle:
            handle.write(b"x" * 5_000)
        capacity = run_cache_capacity([*self.paths, bag], input_count=10, available_bytes=10_000)
        self.assertEqual(capacity, DEFAULT_MAX_ENTRIES)

    def test_lowering_capacity_releases_the_oldest_models(self) -> None:
        cache = ModelWeightCache()
        cache.set_capacity(6)
        _loads(cache, models=6, files=1)
        oldest = cache.get(("vr", ("1", 0, 0), "cpu", ()))
        assert oldest is not None
        cache.set_capacity(DEFAULT_MAX_ENTRIES)
        self.assertIsNone(cache.get(("vr", ("0", 0, 0), "cpu", ())))
        self.assertIsNone(cache.get(("vr", ("2", 0, 0), "cpu", ())))
        self.assertIs(cache.get(("vr", ("1", 0, 0), "cpu", ())), oldest)


class RunModelPathTests(unittest.TestCase):
    def test_splitter_and_cleanup_models_take_part_in_the_run(self) -> None:
        model = SimpleNamespace(
            model_path="/m/main.ckpt",
            vocal_split_model=SimpleNamespace(model_path="/m/split.pth"),
            is_denoise_model=True,
            DENOISER_MODEL="/m/denoise.pth",
            is_deverb_vocals=True,
            DEVERBER_MODEL="/m/deverb.pth",
        )
        self.assertEqual(
            collect_run_model_paths([model]),  # type: ignore[list-item]
            {"/m/main.ckpt", "/m/split.pth", "/m/denoise.pth", "/m/deverb.pth"},
        )


class RunnerCapacityTests(unittest.TestCase):
    def test_a_batch_restores_the_default_when_it_ends(self) -> None:
        from core.job_runner import JobRunner
        from core.settings import Settings

        cache = ModelWeightCache()
        seen: list[int] = []
        runner = JobRunner(Settings.defaults(), repo=mock.MagicMock())
        job = SimpleNamespace(
            inputs=(SimpleNamespace(path="a"), SimpleNamespace(path="b")),
            output="/tmp",
            command="ensemble",
            model_dependencies={},
        )

        def run_one(*_args: object) -> object:
            runner._reserve_weight_cache([], batch_size=1)
            seen.append(cache.max_entries)
            return SimpleNamespace(
                status="success", outputs=(), elapsed_s=0.0, error=None, stopped=False
            )

        sizes: list[int] = []

        def capacity(_paths: object, *, input_count: int, available_bytes: object) -> int:
            sizes.append(input_count)
            return 9

        with (
            mock.patch("engines.model_weight_cache.get_weight_cache", return_value=cache),
            mock.patch("engines.model_weight_cache.run_cache_capacity", side_effect=capacity),
            mock.patch.object(runner, "_run_one_planned", side_effect=run_one),
        ):
            runner._run_resolved(job, mock.MagicMock(), [], False, None, None)  # type: ignore[arg-type]
        self.assertEqual(seen, [9, 9])
        # Measured once: models cached by the first input must not count against it.
        self.assertEqual(sizes, [2])
        self.assertEqual(cache.max_entries, DEFAULT_MAX_ENTRIES)

    def test_one_input_runs_of_a_batch_share_one_capacity(self) -> None:
        """The CLI starts a run per file, so the models must survive between runs."""
        from core.job_runner import JobRunner
        from core.settings import Settings

        cache = ModelWeightCache()
        runner = JobRunner(Settings.defaults(), repo=mock.MagicMock())
        seen: list[int] = []
        sizes: list[int] = []

        def run_one(*_args: object) -> object:
            runner._reserve_weight_cache([], batch_size=1)
            return SimpleNamespace(
                status="success", outputs=(), elapsed_s=0.0, error=None, stopped=False
            )

        def capacity(_paths: object, *, input_count: int, available_bytes: object) -> int:
            sizes.append(input_count)
            return 9

        with (
            mock.patch("engines.model_weight_cache.get_weight_cache", return_value=cache),
            mock.patch("engines.model_weight_cache.run_cache_capacity", side_effect=capacity),
            mock.patch.object(runner, "_run_one_planned", side_effect=run_one),
        ):
            with runner.batch(3):
                for path in ("a", "b", "c"):
                    job = SimpleNamespace(
                        inputs=(SimpleNamespace(path=path),),
                        output="/tmp",
                        command="ensemble",
                        model_dependencies={},
                    )
                    runner._run_resolved(job, mock.MagicMock(), [], False, None, None)  # type: ignore[arg-type]
                    seen.append(cache.max_entries)
            self.assertEqual(cache.max_entries, DEFAULT_MAX_ENTRIES)
        self.assertEqual(seen, [9, 9, 9])
        self.assertEqual(sizes, [3])


if __name__ == "__main__":
    unittest.main()
