from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Any
from unittest.mock import Mock, patch

from cli.execution import (
    BatchOutcome,
    preflight_collisions,
    run_batch,
    run_runner_cli,
    write_manifest,
)
from cli.job import ResolvedJob, _device_override
from cli.profiles import LoadedProfile, load_profile, save_profile
from cli.replay import _flat_settings
from core.blocking_runner import RunResult
from core.export_naming import (
    OutputNamingContext,
    build_output_naming_context,
    format_stem_basename,
)
from core.input_discovery import discover_inputs
from core.job_callbacks import JobCallbacks
from core.job_plan import (
    PlannedInput,
    PlannedOutput,
    ValidationLevel,
)
from core.job_plan import (
    ResolvedJob as CoreResolvedJob,
)
from core.job_runner import InputOutcome, JobRunner
from core.model_identity import ModelArtifacts
from core.settings import Settings


def _planned_input(
    path: str,
    output: str,
    track_base: str,
    stems: tuple[str, ...] = ("Vocals",),
) -> PlannedInput:
    track = os.path.splitext(os.path.basename(path))[0]
    naming = OutputNamingContext(
        input_path=path,
        track=track,
        track_base=track_base,
        export_directory=output,
        extension="wav",
    )
    outputs = tuple(
        PlannedOutput(
            os.path.join(output, f"{format_stem_basename(track_base, stem)}.wav"),
            stem,
        )
        for stem in stems
    )
    return PlannedInput(path, naming, outputs)


def _core_job(
    command: str,
    settings: Settings,
    planned: tuple[PlannedInput, ...],
    output: str,
) -> CoreResolvedJob:
    """A real ``core`` ResolvedJob: ``run_batch`` slices it with dataclasses.replace."""
    return CoreResolvedJob(
        command,
        settings,
        planned,
        (),
        {},
        (),
        ValidationLevel.MODEL,
        0,
        "fingerprint",
        "cpu",
        output,
    )


class InputDiscoveryTests(unittest.TestCase):
    def test_directory_recursion_filters_sorts_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "nested"))
            for name in ("b.wav", "a.mp3", "ignore.txt"):
                open(os.path.join(root, name), "wb").close()
            open(os.path.join(root, "nested", "c.wav"), "wb").close()
            found = discover_inputs([root, os.path.join(root, "a.mp3")], recursive=True)
        self.assertEqual([os.path.basename(path) for path in found], ["a.mp3", "b.wav", "c.wav"])

    def test_empty_directory_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "no matching"):
                discover_inputs([root])


class ProfileTests(unittest.TestCase):
    def test_default_profile_does_not_load_gui(self) -> None:
        with patch("core.settings.Settings.load") as loader:
            settings, profile = load_profile(None)
        self.assertFalse(loader.called)
        self.assertEqual(profile.source, "built-in")
        self.assertEqual(settings, Settings.defaults())

    def test_sparse_profile_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch("cli.profiles.PROFILE_DIR", root):
            saved = LoadedProfile(
                "fast",
                "profile",
                model="mdx:a",
                settings={"process.normalization": True},
            )
            save_profile(saved)
            settings, loaded = load_profile("fast")
        self.assertEqual(loaded.model, "mdx:a")
        self.assertTrue(settings.process.normalization)
        self.assertFalse(settings.process.match_mix_level)

    def test_profile_preserves_list_settings_for_manifest_replay(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch("cli.profiles.PROFILE_DIR", root):
            saved = LoadedProfile(
                "stems", "profile", settings={"mdx.stems_selected": ["Vocals", "Drums"]}
            )
            save_profile(saved)
            settings, _loaded = load_profile("stems")
        self.assertEqual(settings.mdx.stems_selected, ["Vocals", "Drums"])

    def test_manifest_flattening_retains_lists_but_not_internal_maps(self) -> None:
        values = _flat_settings(
            {
                "mdx": {"stems_selected": ["Vocals"]},
                "process": {"model_hash_table": {"x": "y"}},
            }
        )
        self.assertEqual(values["mdx.stems_selected"], ["Vocals"])
        self.assertNotIn("process.model_hash_table", values)

    def test_gui_profile_does_not_double_prefix_canonical_ids(self) -> None:
        settings = Settings.defaults()
        settings.process.method = settings.process.method  # keep
        from core.types import ProcessMethod

        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:UVR-MDX-NET-Inst_HQ_4"
        with patch("cli.profiles.Settings.load", return_value=settings):
            _loaded, profile = load_profile("gui")
        self.assertEqual(profile.model, "mdx:UVR-MDX-NET-Inst_HQ_4")

    def test_gui_profile_preserves_a_noncanonical_primary_value(self) -> None:
        settings = Settings.defaults()
        from core.types import ProcessMethod

        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "UVR-MDX-NET-Inst_HQ_4"
        with patch("cli.profiles.Settings.load", return_value=settings):
            _loaded, profile = load_profile("gui")
        self.assertEqual(profile.model, "UVR-MDX-NET-Inst_HQ_4")

    def test_flatten_keeps_list_settings(self) -> None:
        from cli.profiles import _flatten_settings

        settings = Settings.defaults()
        settings.mdx.stems_selected = ["Vocals", "Drums"]
        flat = _flatten_settings(settings)
        self.assertEqual(flat["mdx.stems_selected"], ["Vocals", "Drums"])

    def test_canonicalize_primary_uses_exact_index_lookup(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.model_identity import ModelRecord
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:model_a"
        record = ModelRecord(
            id='mdx:model_a',
            family='mdx',
            basename='model_a',
            display='Model A',
            backend_name='model_a',
            artifacts=ModelArtifacts('model_a.ckpt'),
            installed=True,
        )
        with patch("cli.job.CliModelLookup") as lookup_cls:
            models = lookup_cls.return_value
            models.lookup.return_value = record
            _canonicalize_model_references(settings, Mock())
        models.lookup.assert_any_call("mdx:model_a", family="mdx", allowed_families=None)
        self.assertEqual(settings.mdx.model, "mdx:model_a")

    def test_canonicalize_ignores_stale_unused_family_primary(self) -> None:
        """GUI profile may keep a stale VR primary while --model selects MDX."""
        from cli.job import _canonicalize_model_references
        from core.model_identity import ModelRecord
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:good"
        settings.vr.model = "vr:stale-missing"
        mdx_record = ModelRecord(
            id='mdx:good',
            family='mdx',
            basename='good',
            display='Good',
            backend_name='good',
            artifacts=ModelArtifacts('good.ckpt'),
            installed=True,
        )

        def lookup(raw: str, **_kwargs: Any) -> ModelRecord:
            if "stale" in str(raw):
                raise ValueError("unknown or unregistered model")
            return mdx_record

        with patch("cli.job.CliModelLookup") as lookup_cls:
            models = lookup_cls.return_value
            models.lookup.side_effect = lookup
            _canonicalize_model_references(settings, Mock())
        self.assertEqual(settings.mdx.model, "mdx:good")

    def test_canonicalize_vocal_splitter_stores_record_id(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.model_identity import ModelRecord
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:good"
        settings.process.vocal_splitter_enabled = True
        settings.process.vocal_splitter = "mdx:split"
        mdx_record = ModelRecord(
            id='mdx:good',
            family='mdx',
            basename='good',
            display='Good',
            backend_name='good',
            artifacts=ModelArtifacts('good.ckpt'),
            installed=True,
        )
        split_record = ModelRecord(
            id='mdx:split',
            family='mdx',
            basename='split',
            display='Split Model',
            backend_name='split',
            artifacts=ModelArtifacts('split.ckpt'),
            installed=True,
        )

        def lookup(raw: str, **_kwargs: Any) -> ModelRecord:
            if "split" in str(raw).casefold():
                return split_record
            return mdx_record

        with patch("cli.job.CliModelLookup") as lookup_cls:
            models = lookup_cls.return_value
            models.lookup.side_effect = lookup
            _canonicalize_model_references(settings, Mock())
        self.assertEqual(settings.process.vocal_splitter, "mdx:split")
        self.assertEqual(settings.mdx.model, "mdx:good")

    def test_canonicalize_secondary_stores_record_id(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.model_identity import ModelRecord
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:good"
        settings.mdx.is_secondary_model_activate = True
        settings.mdx.voc_inst_secondary_model = "mdx:sec"
        primary = ModelRecord(
            id='mdx:good',
            family='mdx',
            basename='good',
            display='Good',
            backend_name='good',
            artifacts=ModelArtifacts('good.ckpt'),
            installed=True,
        )
        secondary = ModelRecord(
            id='mdx:sec',
            family='mdx',
            basename='sec',
            display='Secondary',
            backend_name='sec',
            artifacts=ModelArtifacts('sec.ckpt'),
            installed=True,
        )

        def lookup(raw: str, **_kwargs: Any) -> ModelRecord:
            if "sec" in str(raw).casefold():
                return secondary
            return primary

        with patch("cli.job.CliModelLookup") as lookup_cls:
            models = lookup_cls.return_value
            models.lookup.side_effect = lookup
            _canonicalize_model_references(settings, Mock())
        self.assertEqual(settings.mdx.voc_inst_secondary_model, "mdx:sec")
        self.assertEqual(settings.mdx.model, "mdx:good")

    def test_canonicalize_defers_invalid_inactive_secondary_to_planner(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.model_identity import ModelRecord
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:good"
        settings.mdx.is_secondary_model_activate = True
        settings.mdx.voc_inst_secondary_model = "mdx:secondary"
        settings.mdx.drums_secondary_model = "not-a-canonical-id"
        primary = ModelRecord(
            id="mdx:good",
            family="mdx",
            basename="good",
            display="Good",
            backend_name="good",
            artifacts=ModelArtifacts("good.ckpt"),
            installed=True,
        )
        secondary = ModelRecord(
            id="mdx:secondary",
            family="mdx",
            basename="secondary",
            display="Secondary",
            backend_name="secondary",
            artifacts=ModelArtifacts("secondary.ckpt"),
            installed=True,
        )

        def lookup(raw: str, **_kwargs: Any) -> ModelRecord:
            if raw == primary.id:
                return primary
            if raw == secondary.id:
                return secondary
            raise ValueError("not a canonical model ID")

        models = Mock()
        models.lookup.side_effect = lookup
        identities = _canonicalize_model_references(settings, Mock(), models=models)

        self.assertEqual(settings.mdx.drums_secondary_model, "not-a-canonical-id")
        self.assertNotIn("mdx.drums_secondary_model", identities)

    def test_canonicalize_preserves_whitespace_in_active_splitter_id(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:good"
        settings.process.vocal_splitter_enabled = True
        settings.process.vocal_splitter = " mdx:split "
        models = Mock()

        def lookup(raw: str, **_kwargs: Any) -> Mock:
            if raw in {"mdx:good", "mdx:split"}:
                return Mock(id=raw)
            raise ValueError("not a canonical model ID")

        models.lookup.side_effect = lookup

        with self.assertRaisesRegex(ValueError, "canonical"):
            _canonicalize_model_references(settings, Mock(), models=models)

        self.assertEqual(settings.process.vocal_splitter, " mdx:split ")

    def test_canonicalize_preserves_whitespace_in_active_preproc_id(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.DEMUCS
        settings.demucs.model = "demucs:good"
        settings.demucs.is_pre_proc_model_activate = True
        settings.demucs.pre_proc_model = " vr:preproc "
        models = Mock()

        def lookup(raw: str, **_kwargs: Any) -> Mock:
            if raw in {"demucs:good", "vr:preproc"}:
                return Mock(id=raw)
            raise ValueError("not a canonical model ID")

        models.lookup.side_effect = lookup

        with self.assertRaisesRegex(ValueError, "canonical"):
            _canonicalize_model_references(settings, Mock(), models=models)

        self.assertEqual(settings.demucs.pre_proc_model, " vr:preproc ")

    def test_canonicalize_keeps_exact_active_preproc_id(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.model_identity import ModelRecord
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.DEMUCS
        settings.demucs.model = "demucs:good"
        settings.demucs.is_pre_proc_model_activate = True
        settings.demucs.pre_proc_model = "vr:preproc"
        records = {
            "demucs:good": ModelRecord(
                id="demucs:good",
                family="demucs",
                basename="good",
                display="Good",
                backend_name="good",
                artifacts=ModelArtifacts("good.yaml"),
                installed=True,
            ),
            "vr:preproc": ModelRecord(
                id="vr:preproc",
                family="vr",
                basename="preproc",
                display="Preproc",
                backend_name="preproc",
                artifacts=ModelArtifacts("preproc.pth"),
                installed=True,
            ),
        }
        models = Mock()
        models.lookup.side_effect = lambda raw, **_kwargs: records[raw]

        identities = _canonicalize_model_references(settings, Mock(), models=models)

        self.assertEqual(settings.demucs.pre_proc_model, "vr:preproc")
        self.assertEqual(identities["demucs.pre_proc_model"]["id"], "vr:preproc")

    def test_canonicalize_preserves_whitespace_in_inactive_secondary_id(self) -> None:
        from cli.job import _canonicalize_model_references
        from core.types import ProcessMethod

        settings = Settings.defaults()
        settings.process.method = ProcessMethod.MDX
        settings.mdx.model = "mdx:good"
        settings.mdx.is_secondary_model_activate = True
        settings.mdx.voc_inst_secondary_model = " mdx:secondary "
        models = Mock()

        def lookup(raw: str, **_kwargs: Any) -> Mock:
            if raw in {"mdx:good", "mdx:secondary"}:
                return Mock(id=raw)
            raise ValueError("not a canonical model ID")

        models.lookup.side_effect = lookup

        identities = _canonicalize_model_references(settings, Mock(), models=models)

        self.assertEqual(settings.mdx.voc_inst_secondary_model, " mdx:secondary ")
        self.assertNotIn("mdx.voc_inst_secondary_model", identities)


class PlannedSettingsReturnTests(unittest.TestCase):
    """CLI ResolvedJob.settings must be the JobResolver copy, not the pre-copy."""

    def _planned_effective(self, settings: Settings) -> Mock:
        effective = Mock()
        effective.settings = settings
        effective.diagnostics = ()
        effective.to_dict.return_value = {}
        return effective

    def test_separate_job_returns_resolver_settings(self) -> None:
        from cli.job import resolve_separate_job
        from core.model_identity import ModelRecord

        pre_settings = Settings.defaults()
        pre_settings.mdx.model = "MDX-Net: Display"
        planned = Settings.defaults()
        planned.mdx.model = "mdx:planned-id"
        record = ModelRecord(
            id='mdx:planned-id',
            family='mdx',
            basename='planned-id',
            display='Display',
            backend_name='planned-id',
            artifacts=ModelArtifacts('planned-id.ckpt'),
            installed=True,
        )
        profile = LoadedProfile("defaults", "built-in")
        args = argparse.Namespace(
            model="mdx:planned-id",
            stems=None,
            long_chunk_seconds=None,
            long_chunk_overlap=None,
            vocal_split=None,
            device=None,
            on_exists="fail",
        )
        models = Mock()
        models.lookup.return_value = record
        with (
            patch(
                "cli.job._base_resolve", return_value=(pre_settings, profile, ["/a.wav"], "/out")
            ),
            patch("cli.job.CliModelLookup", return_value=models),
            patch("cli.job.ModelRepository"),
            patch("cli.job._canonicalize_model_references", return_value={}),
            patch("cli.job._device_pairs", return_value=([], False)),
            patch("cli.job.SettingsResolver") as resolver_cls,
            patch("core.job_plan.JobResolver") as job_resolver_cls,
        ):
            resolver_cls.return_value.resolve.return_value = (pre_settings, {})
            job_resolver_cls.return_value.resolve.return_value = self._planned_effective(planned)
            job = resolve_separate_job(args)
        self.assertIs(job.settings, planned)
        self.assertEqual(job.settings.mdx.model, "mdx:planned-id")

    def test_ensemble_job_returns_resolver_settings(self) -> None:
        from cli.job import resolve_ensemble_job
        from core.model_identity import ModelRecord

        pre_settings = Settings.defaults()
        pre_settings.ensemble.selected_models = ["MDX-Net: A", "MDX-Net: B"]
        planned = Settings.defaults()
        planned.ensemble.selected_models = ["mdx:a", "mdx:b"]
        records = [
            ModelRecord(
                id='mdx:a',
                family='mdx',
                basename='a',
                display='A',
                backend_name='a',
                artifacts=ModelArtifacts('a.ckpt'),
                installed=True,
            ),
            ModelRecord(
                id='mdx:b',
                family='mdx',
                basename='b',
                display='B',
                backend_name='b',
                artifacts=ModelArtifacts('b.ckpt'),
                installed=True,
            ),
        ]
        profile = LoadedProfile("defaults", "built-in")
        args = argparse.Namespace(
            ensemble=None,
            models=["mdx:a", "mdx:b"],
            main_stem="pair.vocals_instrumental",
            stems=None,
            long_chunk_seconds=None,
            long_chunk_overlap=None,
            algorithm=None,
            wav_ensemble=None,
            save_all_outputs=None,
            device=None,
            on_exists="fail",
        )
        models = Mock()
        models.lookup.side_effect = records
        with (
            patch(
                "cli.job._base_resolve", return_value=(pre_settings, profile, ["/a.wav"], "/out")
            ),
            patch("cli.job.CliModelLookup", return_value=models),
            patch("cli.job.ModelRepository"),
            patch("cli.job._canonicalize_model_references", return_value={}),
            patch("cli.job._device_pairs", return_value=([], False)),
            patch("cli.job.SettingsResolver") as resolver_cls,
            patch("core.job_plan.JobResolver") as job_resolver_cls,
        ):
            resolver_cls.return_value.resolve.return_value = (pre_settings, {})
            job_resolver_cls.return_value.resolve.return_value = self._planned_effective(planned)
            job = resolve_ensemble_job(args)
        self.assertIs(job.settings, planned)
        self.assertEqual(job.settings.ensemble.selected_models, ["mdx:a", "mdx:b"])

    def test_ensemble_job_persists_member_ids_before_planning(self) -> None:
        """CLI persist must match GUI persist: ids, not Arch: Display tags."""
        from cli.job import resolve_ensemble_job
        from core.model_identity import ModelRecord

        settings = Settings.defaults()
        planned = Settings.defaults()
        planned.ensemble.selected_models = ["mdx:a", "mdx:b"]
        records = [
            ModelRecord(
                id='mdx:a',
                family='mdx',
                basename='a',
                display='A',
                backend_name='a',
                artifacts=ModelArtifacts('a.ckpt'),
                installed=True,
            ),
            ModelRecord(
                id='mdx:b',
                family='mdx',
                basename='b',
                display='B',
                backend_name='b',
                artifacts=ModelArtifacts('b.ckpt'),
                installed=True,
            ),
        ]
        profile = LoadedProfile("defaults", "built-in")
        args = argparse.Namespace(
            ensemble=None,
            models=["mdx:a", "mdx:b"],
            main_stem="pair.vocals_instrumental",
            stems=None,
            long_chunk_seconds=None,
            long_chunk_overlap=None,
            algorithm=None,
            wav_ensemble=None,
            save_all_outputs=None,
            device=None,
            on_exists="fail",
        )
        captured: dict[str, list[str]] = {}

        def capture_spec(spec: Any, _level: Any, **_kwargs: Any) -> Any:
            captured["selected_models"] = list(spec.settings.ensemble.selected_models)
            return self._planned_effective(planned)

        models = Mock()
        models.lookup.side_effect = records
        with (
            patch("cli.job._base_resolve", return_value=(settings, profile, ["/a.wav"], "/out")),
            patch("cli.job.CliModelLookup", return_value=models),
            patch("cli.job.ModelRepository"),
            patch("cli.job._canonicalize_model_references", return_value={}),
            patch("cli.job._device_pairs", return_value=([], False)),
            patch("cli.job.SettingsResolver") as resolver_cls,
            patch("core.job_plan.JobResolver") as job_resolver_cls,
        ):
            resolver_cls.return_value.resolve.side_effect = lambda incoming, **_kwargs: (
                incoming,
                {},
            )
            job_resolver_cls.return_value.resolve.side_effect = capture_spec
            resolve_ensemble_job(args)
        self.assertEqual(captured["selected_models"], ["mdx:a", "mdx:b"])

    def test_separate_vocal_split_override_uses_record_id(self) -> None:
        from cli.job import resolve_separate_job
        from core.model_identity import ModelRecord

        settings = Settings.defaults()
        planned = Settings.defaults()
        model = ModelRecord(
            id='mdx:lead',
            family='mdx',
            basename='lead',
            display='Lead',
            backend_name='lead',
            artifacts=ModelArtifacts('lead.ckpt'),
            installed=True,
        )
        splitter = ModelRecord(
            id='mdx:split',
            family='mdx',
            basename='split',
            display='Split',
            backend_name='split',
            artifacts=ModelArtifacts('split.ckpt'),
            installed=True,
        )
        profile = LoadedProfile("defaults", "built-in")
        args = argparse.Namespace(
            model="mdx:lead",
            stems=None,
            long_chunk_seconds=None,
            long_chunk_overlap=None,
            vocal_split="mdx:split",
            device=None,
            on_exists="fail",
        )
        captured: dict[str, str | None] = {}

        def collect(_args: Any, resolved_vocal_splitter: str | None = None) -> list:
            captured["splitter"] = resolved_vocal_splitter
            return []

        models = Mock()
        models.lookup.side_effect = [model, splitter]
        with (
            patch("cli.job._base_resolve", return_value=(settings, profile, ["/a.wav"], "/out")),
            patch("cli.job.CliModelLookup", return_value=models),
            patch("cli.job.resolve_splitter_identity", return_value="mdx:split"),
            patch("cli.job.ModelRepository"),
            patch("cli.job._canonicalize_model_references", return_value={}),
            patch("cli.job._device_pairs", return_value=([], False)),
            patch("cli.job.collect_overrides", side_effect=collect),
            patch("cli.job.SettingsResolver") as resolver_cls,
            patch("core.job_plan.JobResolver") as job_resolver_cls,
        ):
            resolver_cls.return_value.resolve.return_value = (settings, {})
            job_resolver_cls.return_value.resolve.return_value = self._planned_effective(planned)
            resolve_separate_job(args)
        self.assertEqual(captured["splitter"], "mdx:split")


class DeviceResolutionTests(unittest.TestCase):
    def test_directml_sets_the_backend_flag(self) -> None:
        self.assertIn(("process.use_directml", True), _device_override("directml:1"))

    def test_cpu_clears_a_profile_directml_flag(self) -> None:
        pairs = _device_override("cpu")
        self.assertIn(("process.use_gpu", False), pairs)
        self.assertIn(("process.use_directml", False), pairs)


def _args(**values: Any) -> argparse.Namespace:
    defaults = dict(
        on_exists="fail",
        fail_fast=False,
        report="human",
        quiet=True,
        manifest=False,
        manifest_out=None,
        job_id="job-test",
    )
    defaults.update(values)
    return argparse.Namespace(**defaults)


class BatchExecutionTests(unittest.TestCase):
    def test_signal_handler_stops_cooperatively_then_forces(self) -> None:
        handlers: dict[int, Any] = {}
        runner = Mock()

        def install(signum: int, handler: Any) -> None:
            handlers[signum] = handler

        def blocking(*_args: Any, **_kwargs: Any) -> RunResult:
            import signal

            handlers[signal.SIGINT](signal.SIGINT, None)
            handlers[signal.SIGINT](signal.SIGINT, None)
            return RunResult(0.1, stopped=True)

        with (
            patch("cli.execution.signal.getsignal", return_value=object()),
            patch("cli.execution.signal.signal", side_effect=install),
            patch("cli.execution.run_blocking", side_effect=blocking),
        ):
            result = run_runner_cli(runner, lambda _callbacks: None, print_console=False)
        self.assertTrue(result.interrupted)
        self.assertEqual(
            [call.kwargs["force"] for call in runner.stop.call_args_list],
            [False, True],
        )

    def test_engine_console_uses_stderr_without_touching_machine_stdout(self) -> None:
        out, err = io.StringIO(), io.StringIO()

        def blocking(*_args: Any, **kwargs: Any) -> RunResult:
            kwargs["on_console"]("engine line")
            return RunResult(0.1, completed=True)

        with (
            patch("cli.execution.signal.getsignal", return_value=object()),
            patch("cli.execution.signal.signal"),
            patch("cli.execution.run_blocking", side_effect=blocking),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            result = run_runner_cli(Mock(), lambda _callbacks: None, print_console=True)
        self.assertTrue(result.ok)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "engine line\n")

    def make_job(self, root: str, inputs: list[str]) -> ResolvedJob:
        settings = Settings.defaults()
        settings.process.export_path = root
        planned = tuple(
            _planned_input(path, root, os.path.splitext(os.path.basename(path))[0])
            for path in inputs
        )
        return ResolvedJob(
            command="separate",
            settings=settings,
            profile=LoadedProfile("defaults", "built-in"),
            inputs=inputs,
            output=root,
            plan={"identity": {"id": "mdx:a", "hash": "h"}},
            resolved=_core_job("separate", settings, planned, root),
        )

    def test_continue_on_error_promotes_success_and_returns_partial(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            inputs = [os.path.join(root, "a.wav"), os.path.join(root, "b.wav")]
            for path in inputs:
                open(path, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, inputs)

            def one(
                self: JobRunner, planned: PlannedInput, _callbacks: JobCallbacks
            ) -> InputOutcome:
                if planned.path.endswith("b.wav"):
                    return InputOutcome(planned.path, "failed", error="bad", elapsed_s=0.1)
                name = f"{format_stem_basename(planned.naming.track_base, 'Vocals')}.wav"
                path = os.path.join(self.settings.process.export_path, name)
                os.makedirs(self.settings.process.export_path, exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                return InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1)

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch.object(JobRunner, "_run_one_planned", one),
            ):
                outcome = run_batch(_args(), job)
            self.assertEqual(outcome.exit_code, 3)
            self.assertTrue(os.path.isfile(os.path.join(output, "a (Vocals).wav")))
            self.assertFalse(os.path.exists(os.path.join(output, ".uvr-tmp")))

    def test_fail_collision_stops_before_processing(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "song.wav")
            open(source, "wb").close()
            output = os.path.join(root, "out")
            os.makedirs(output)
            open(os.path.join(output, "song (Vocals).wav"), "wb").close()
            with self.assertRaises(FileExistsError):
                # Promotion-time race enforcement.
                from cli.execution import _promote

                stage = os.path.join(root, "stage")
                os.makedirs(stage)
                open(os.path.join(stage, "song (Vocals).wav"), "wb").close()
                _promote(
                    stage,
                    output,
                    "fail",
                    destinations=[os.path.join(output, "song (Vocals).wav")],
                )
            with self.assertRaises(ValueError):
                preflight_collisions(self.make_job(output, [source]), "fail")

    def test_manifest_contains_settings_and_job_spec(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "manifest.json")
            job = self.make_job(root, ["/a.wav"])
            result = write_manifest(
                _args(manifest_out=path),
                job,
                BatchOutcome(
                    "success", 1.0, [{"input": "/a.wav", "status": "success", "outputs": []}]
                ),
            )
            self.assertEqual(result, path)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload["schema_version"], 3)
            self.assertEqual(payload["model_dependencies"], {})
            self.assertEqual(
                payload["model_identity_digest"],
                "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
            )
            self.assertIn("settings", payload)
            self.assertEqual(payload["job_spec"]["inputs"], ["/a.wav"])

    def test_same_basename_inputs_receive_deterministic_names(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            first = os.path.join(root, "one", "song.wav")
            second = os.path.join(root, "two", "song.wav")
            os.makedirs(os.path.dirname(first))
            os.makedirs(os.path.dirname(second))
            open(first, "wb").close()
            open(second, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, [first, second])
            job.resolved = _core_job(
                "separate",
                job.settings,
                (
                    _planned_input(first, output, "1-song"),
                    _planned_input(second, output, "2-song"),
                ),
                output,
            )

            def one(
                self: JobRunner, planned: PlannedInput, _callbacks: JobCallbacks
            ) -> InputOutcome:
                name = f"{format_stem_basename(planned.naming.track_base, 'Vocals')}.wav"
                path = os.path.join(self.settings.process.export_path, name)
                os.makedirs(self.settings.process.export_path, exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                return InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1)

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch.object(JobRunner, "_run_one_planned", one),
            ):
                outcome = run_batch(_args(), job)
            self.assertEqual(outcome.exit_code, 0)
            self.assertTrue(os.path.isfile(os.path.join(output, "1-song (Vocals).wav")))
            self.assertTrue(os.path.isfile(os.path.join(output, "2-song (Vocals).wav")))

    def test_multi_file_ensemble_promotes_retained_members(self) -> None:
        """Member names carry the batch index although each worker sees one file."""
        with tempfile.TemporaryDirectory() as root:
            inputs = [os.path.join(root, folder, "song.wav") for folder in ("one", "two")]
            for path in inputs:
                os.makedirs(os.path.dirname(path))
                open(path, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, inputs)
            job.command = "ensemble"
            job.settings.ensemble.save_all_outputs = True
            planned = []
            for index, path in enumerate(inputs, start=1):
                naming = build_output_naming_context(
                    job.settings,
                    path,
                    export_path=output,
                    file_index=index,
                    file_total=len(inputs),
                    ensemble_label="Ensembled",
                    force_ensemble_label=True,
                )
                final = f"{format_stem_basename(naming.track_base, 'Vocals')}.wav"
                planned.append(
                    PlannedInput(
                        path, naming, (PlannedOutput(os.path.join(output, final), "Vocals"),)
                    )
                )
            job.resolved = _core_job("ensemble", job.settings, tuple(planned), output)

            def separate(
                self: JobRunner, paths: list[str], _callbacks: JobCallbacks, _mode: str
            ) -> None:
                stage = self.settings.process.export_path
                # One folder for both inputs, as when two runs share a timestamp.
                members = os.path.join(stage, "Ensembled_Outputs_1")
                os.makedirs(members)
                for index, path in enumerate(paths, start=1):
                    kwargs: dict[str, Any] = {"file_index": index, "file_total": len(paths)}
                    final = self._naming_for_file(path, export_path=stage, **kwargs)
                    bases = [(stage, final.track_base)]
                    for model in ("Model A", "Model B"):
                        member = self._ensemble_member_naming_for_file(
                            path, export_path=members, model_label=model, **kwargs
                        )
                        bases.append((members, member.track_base))
                    for directory, base in bases:
                        name = f"{format_stem_basename(base, 'Vocals')}.wav"
                        with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
                            handle.write(path)

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch.object(JobRunner, "_run_separation", separate),
            ):
                outcome = run_batch(_args(), job)

            self.assertEqual([item.get("error") for item in outcome.inputs], [None, None])
            members = os.path.join(output, "Ensembled_Outputs_1")
            for index, source in enumerate(inputs, start=1):
                for path in (
                    os.path.join(output, f"{index}-song Ensembled (Vocals).wav"),
                    os.path.join(members, f"{index}-song Model A (Vocals).wav"),
                    os.path.join(members, f"{index}-song Model B (Vocals).wav"),
                ):
                    with open(path, encoding="utf-8") as handle:
                        self.assertEqual(handle.read(), source)

    def test_run_batch_passes_final_planned_for_runner_rebase(self) -> None:
        """planned stays under job.output; JobRunner rebases once onto the stage."""
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "song.wav")
            open(source, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, [source])
            captured: dict[str, Any] = {}

            def one(
                self: JobRunner, planned: PlannedInput, _callbacks: JobCallbacks
            ) -> InputOutcome:
                captured["planned"] = planned
                captured["planned_output_root"] = self._run_output_root
                captured["stage"] = self.settings.process.export_path
                naming = self._naming_for_file(
                    planned.path,
                    export_path=self.settings.process.export_path,
                )
                captured["rebased"] = naming
                name = f"{format_stem_basename(naming.track_base, 'Vocals')}.wav"
                os.makedirs(naming.export_directory, exist_ok=True)
                path = os.path.join(naming.export_directory, name)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                return InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1)

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch.object(JobRunner, "_run_one_planned", one),
            ):
                outcome = run_batch(_args(), job)
            self.assertEqual(outcome.exit_code, 0)
            planned = captured["planned"]
            self.assertEqual(
                os.path.abspath(planned.naming.export_directory),
                os.path.abspath(output),
            )
            self.assertEqual(
                os.path.abspath(captured["planned_output_root"]),
                os.path.abspath(output),
            )
            self.assertEqual(
                os.path.abspath(captured["rebased"].export_directory),
                os.path.abspath(captured["stage"]),
            )
            self.assertTrue(os.path.isfile(os.path.join(output, "song (Vocals).wav")))

    def test_run_batch_uses_start_resolved_with_stage_export_paths(self) -> None:
        captured: dict[str, Any] = {}

        def fake_start_resolved(
            _self: JobRunner, job: Any, callbacks: JobCallbacks, **kwargs: Any
        ) -> None:
            captured["job_output"] = job.output
            captured["export_paths"] = kwargs.get("export_paths")
            captured["planned_dir"] = job.inputs[0].naming.export_directory
            if callbacks.on_complete:
                callbacks.on_complete()

        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "song.wav")
            open(source, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, [source])
            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch("core.job_runner.JobRunner.start_resolved", fake_start_resolved),
            ):
                run_batch(_args(), job)
        paths = captured["export_paths"]
        self.assertTrue(paths)
        self.assertTrue(str(paths[0]).startswith(str(captured["job_output"])))
        self.assertIn(".uvr-tmp", str(paths[0]))
        self.assertEqual(captured["planned_dir"], captured["job_output"])

    def test_run_batch_interrupt_does_not_relabel_promoted_success(self) -> None:
        """Force-stop after one success must not duplicate that path as interrupted."""
        with tempfile.TemporaryDirectory() as root:
            inputs = [os.path.join(root, "a.wav"), os.path.join(root, "b.wav")]
            for path in inputs:
                open(path, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, inputs)

            def fake_start_resolved(
                self: JobRunner, batch_job: Any, callbacks: JobCallbacks, **kwargs: Any
            ) -> None:
                planned = batch_job.inputs[0]
                stage = kwargs["export_paths"][0]
                name = f"{format_stem_basename(planned.naming.track_base, 'Vocals')}.wav"
                path = os.path.join(stage, name)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                self.last_outcomes = (
                    InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1),
                )
                if callbacks.on_stopped:
                    callbacks.on_stopped()

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch("core.job_runner.JobRunner.start_resolved", fake_start_resolved),
            ):
                outcome = run_batch(_args(), job)

            paths = [item["input"] for item in outcome.inputs]
            self.assertEqual(paths.count(inputs[0]), 1)
            self.assertEqual(outcome.inputs[0]["status"], "success")
            self.assertEqual(outcome.inputs[1]["status"], "failed")
            self.assertEqual(outcome.inputs[1]["error"], "interrupted")
            self.assertEqual(outcome.inputs[1]["input"], inputs[1])
            self.assertTrue(outcome.interrupted)
            self.assertEqual(outcome.exit_code, 130)
            self.assertTrue(os.path.isfile(os.path.join(output, "a (Vocals).wav")))

    def test_run_batch_interrupt_with_empty_outcomes_emits_interrupted_row(self) -> None:
        """Interrupt before any InputOutcome must not report status success."""
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "song.wav")
            open(source, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, [source])

            def fake_start_resolved(
                self: JobRunner, _job: Any, callbacks: JobCallbacks, **_kwargs: Any
            ) -> None:
                self.last_outcomes = ()
                if callbacks.on_stopped:
                    callbacks.on_stopped()

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch("core.job_runner.JobRunner.start_resolved", fake_start_resolved),
            ):
                outcome = run_batch(_args(), job)

            self.assertTrue(outcome.interrupted)
            self.assertEqual(outcome.exit_code, 130)
            self.assertNotEqual(outcome.status, "success")
            self.assertEqual(len(outcome.inputs), 1)
            self.assertEqual(outcome.inputs[0]["status"], "failed")
            self.assertEqual(outcome.inputs[0]["error"], "interrupted")
            self.assertEqual(outcome.inputs[0]["input"], source)

    def test_run_batch_promotes_each_input_before_the_next_one_runs(self) -> None:
        """A mid-batch death must not take completed inputs down with it."""
        with tempfile.TemporaryDirectory() as root:
            inputs = [os.path.join(root, "a.wav"), os.path.join(root, "b.wav")]
            for path in inputs:
                open(path, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, inputs)
            seen: list[list[str]] = []

            def one(
                self: JobRunner, planned: PlannedInput, _callbacks: JobCallbacks
            ) -> InputOutcome:
                seen.append(sorted(name for name in os.listdir(output) if name != ".uvr-tmp"))
                name = f"{format_stem_basename(planned.naming.track_base, 'Vocals')}.wav"
                os.makedirs(self.settings.process.export_path, exist_ok=True)
                path = os.path.join(self.settings.process.export_path, name)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                return InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1)

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch.object(JobRunner, "_run_one_planned", one),
            ):
                outcome = run_batch(_args(), job)

            self.assertEqual(outcome.exit_code, 0)
            self.assertEqual(seen[0], [])
            self.assertEqual(seen[1], ["a (Vocals).wav"])

    def test_run_batch_slices_one_planned_input_per_run(self) -> None:
        batches: list[tuple[str, ...]] = []
        stages: list[tuple[str, ...]] = []

        def fake_start_resolved(
            self: JobRunner, batch_job: Any, callbacks: JobCallbacks, **kwargs: Any
        ) -> None:
            batches.append(tuple(item.path for item in batch_job.inputs))
            stages.append(tuple(kwargs["export_paths"]))
            self.last_outcomes = tuple(
                InputOutcome(item.path, "skipped", elapsed_s=0.0) for item in batch_job.inputs
            )
            if callbacks.on_complete:
                callbacks.on_complete()

        with tempfile.TemporaryDirectory() as root:
            inputs = [os.path.join(root, "a.wav"), os.path.join(root, "b.wav")]
            for path in inputs:
                open(path, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, inputs)
            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch("core.job_runner.JobRunner.start_resolved", fake_start_resolved),
            ):
                run_batch(_args(), job)

        self.assertEqual(batches, [(inputs[0],), (inputs[1],)])
        self.assertEqual([len(item) for item in stages], [1, 1])
        self.assertNotEqual(stages[0][0], stages[1][0])

    def test_run_batch_jsonl_events_interleave_per_input(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            inputs = [os.path.join(root, "a.wav"), os.path.join(root, "b.wav")]
            for path in inputs:
                open(path, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, inputs)

            def one(
                self: JobRunner, planned: PlannedInput, _callbacks: JobCallbacks
            ) -> InputOutcome:
                name = f"{format_stem_basename(planned.naming.track_base, 'Vocals')}.wav"
                os.makedirs(self.settings.process.export_path, exist_ok=True)
                path = os.path.join(self.settings.process.export_path, name)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                return InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1)

            out = io.StringIO()
            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch.object(JobRunner, "_run_one_planned", one),
                redirect_stdout(out),
            ):
                run_batch(_args(report="jsonl"), job)

            events = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertEqual(
                [(item["event"], item.get("phase"), item["input"]) for item in events],
                [
                    ("progress", "input_started", inputs[0]),
                    ("input_finished", None, inputs[0]),
                    ("progress", "input_started", inputs[1]),
                    ("input_finished", None, inputs[1]),
                ],
            )

    def test_run_batch_unexpected_failure_after_success_is_not_success(self) -> None:
        """A runner-level raise mid-batch must fail the in-flight input."""
        with tempfile.TemporaryDirectory() as root:
            inputs = [os.path.join(root, "a.wav"), os.path.join(root, "b.wav")]
            for path in inputs:
                open(path, "wb").close()
            output = os.path.join(root, "out")
            job = self.make_job(output, inputs)

            def fake_start_resolved(
                self: JobRunner, batch_job: Any, callbacks: JobCallbacks, **kwargs: Any
            ) -> None:
                planned = batch_job.inputs[0]
                if planned.path.endswith("b.wav"):
                    self.last_outcomes = ()
                    if callbacks.on_error:
                        callbacks.on_error(RuntimeError("boom"))
                    return
                stage = kwargs["export_paths"][0]
                name = f"{format_stem_basename(planned.naming.track_base, 'Vocals')}.wav"
                path = os.path.join(stage, name)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                self.last_outcomes = (
                    InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1),
                )
                if callbacks.on_complete:
                    callbacks.on_complete()

            with (
                patch.object(JobRunner, "resolve_models", return_value=[]),
                patch("core.job_runner.JobRunner.start_resolved", fake_start_resolved),
            ):
                outcome = run_batch(_args(), job)

            self.assertEqual(
                [(item["input"], item["status"]) for item in outcome.inputs],
                [(inputs[0], "success"), (inputs[1], "failed")],
            )
            self.assertIn("RuntimeError: boom", outcome.inputs[1]["error"])
            self.assertEqual(outcome.status, "partial")
            self.assertEqual(outcome.exit_code, 3)
            self.assertTrue(os.path.isfile(os.path.join(output, "a (Vocals).wav")))

    def test_run_batch_ensemble_calls_resolve_models(self) -> None:
        """Ensemble jobs share models via resolve_models (ENSEMBLE_MODE assemble)."""
        from bundled.constants import ENSEMBLE_MODE
        from core.types import ProcessMethod

        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, "a.wav")
            open(source, "wb").close()
            output = os.path.join(root, "out")
            settings = Settings.defaults()
            settings.process.method = ProcessMethod.ENSEMBLE
            settings.process.export_path = output
            planned = (_planned_input(source, output, "a"),)
            job = ResolvedJob(
                command="ensemble",
                settings=settings,
                profile=LoadedProfile("defaults", "built-in"),
                inputs=[source],
                output=output,
                plan={"identity": {"id": "ensemble", "hash": "h"}},
                resolved=_core_job("ensemble", settings, planned, output),
            )
            fake_models = [object(), object()]
            captured: dict[str, Any] = {}

            def one(
                self: JobRunner, planned: PlannedInput, _callbacks: JobCallbacks
            ) -> InputOutcome:
                captured["models"] = self._run_models
                captured["shared_runner"] = self
                name = f"{format_stem_basename('a', 'Vocals')}.wav"
                path = os.path.join(self.settings.process.export_path, name)
                os.makedirs(self.settings.process.export_path, exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(b"ok")
                return InputOutcome(planned.path, "success", outputs=(path,), elapsed_s=0.1)

            with (
                patch("core.job_runner.assemble_model", return_value=fake_models) as assemble,
                patch.object(JobRunner, "_run_one_planned", one),
            ):
                outcome = run_batch(_args(), job)

            self.assertEqual(outcome.exit_code, 0)
            assemble.assert_called_once()
            self.assertEqual(assemble.call_args.kwargs.get("arch_type"), ENSEMBLE_MODE)
            self.assertEqual(captured["models"], fake_models)
            self.assertIsInstance(captured["shared_runner"], JobRunner)


class SettingPathsTests(unittest.TestCase):
    def test_setting_paths_include_audio_and_ui(self) -> None:
        from cli.commands.settings_fields import setting_paths as _setting_paths

        paths = _setting_paths()
        self.assertIn("audio_tools.apollo_model", paths)
        self.assertIn("ui.confirm_processing_plan", paths)


if __name__ == "__main__":
    unittest.main()
