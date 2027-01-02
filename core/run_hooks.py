"""Single- and ensemble-mode file-pass hooks for :func:`run_models_on_files`.

:class:`~core.job_runner.JobRunner` stays the thread/lifecycle owner and
supplies these hooks to the shared loop. This module must not import
``JobRunner`` (runtime cycle). :mod:`core.run_loop` must not import this
module.
"""

from __future__ import annotations

import os
import time
from typing import Any, List, Sequence, cast

from bundled.constants import WAV
from core.processing_phase import ProcessingPhase

from .audio_io import resolve_wav_type_set
from .debug_log import debug_elapsed
from .ensemble_pair_consistent import resolve_pair_consistent_plan
from .ensembler import (
    CollectedStem,
    Ensembler,
    planned_ensemble_stems,
)
from .model_config import ModelConfig
from .run_estimate import combine_progress_local_step
from .run_loop import FileState, _write_captured_stems
from .stem_levels import StemLevelStats, export_format_can_clip, scale_audio
from .stem_roles import StemRoleId
from .stems import StemRoute, StemRouteKind, run_export_routes, select_stem_routes


def _filter_final_collected_stems(
    stems: list[CollectedStem], focus: str, selected_roles: Sequence[str] = ()
) -> list[CollectedStem]:
    """Apply final focus without losing raw-literal collection identity."""
    if not focus:
        from .ensemble_selection import select_ensemble_subset

        selected, missing = select_ensemble_subset(stems, selected_roles)
        if missing:
            raise ValueError("Selected ensemble outputs unavailable: " + ", ".join(missing))
        return list(selected)
    routes = tuple(
        StemRoute(
            native=None,
            role=collected.role,
            label=collected.filename_tag,
            filename_tag=collected.filename_tag,
            kind=StemRouteKind.DERIVED,
            selected_by_default=True,
            selection_scope=collected.raw_scope,
        )
        for collected in stems
    )
    selection = select_stem_routes(routes, focus)
    if selection.requested.startswith("raw:") and len(selection.routes) != 1:
        return []
    if not selection.routes:
        return stems
    allowed_groups = {
        collected.group_key
        for collected, route in zip(stems, routes, strict=True)
        if route in selection.routes
    }
    return [collected for collected in stems if collected.group_key in allowed_groups]


def _model_output_label(model: ModelConfig) -> str:
    """Return the user-facing model label for export paths and test mode."""
    return (
        str(getattr(model, "model_display_label", "") or "")
        or str(getattr(model, "model_name", "") or "")
        or str(getattr(model, "model_basename", "") or "")
    )


def _collect_stem_levels(runner: Any, state: FileState) -> None:
    """Merge the level measurement of the chunk that just finished."""
    stats = getattr(runner, "_last_stem_levels", None)
    if not isinstance(stats, StemLevelStats):
        return
    previous = state.scratch.get("stem_levels")
    state.scratch["stem_levels"] = stats if previous is None else previous.merged(stats)


def _resolve_stem_gain(state: FileState) -> float:
    """One gain for the whole track, from every chunk of the current model."""
    stats = state.scratch.pop("stem_levels", None)
    if stats is None:
        return 1.0
    gain, messages = stats.resolve()
    for message in messages:
        state.callbacks.console(f"{message}\n")
    return gain


def _prevents_clipping(settings: Any) -> bool:
    return bool(settings.process.prevent_export_clipping) and export_format_can_clip(
        settings.process.save_format.value, resolve_wav_type_set(settings)
    )


class _SingleRunHooks:
    """Single-method naming, stem concat, and export for :func:`run_models_on_files`."""

    process_kind = "separation"

    def __init__(self, export_path: str, amp_threshold: float) -> None:
        self.export_path = export_path
        self.amp_threshold = amp_threshold

    def before_file(self, runner: Any, state: FileState) -> None:
        return

    def export_and_base(self, runner: Any, state: FileState, model: Any) -> tuple[str, str]:
        model_label = _model_output_label(model)
        state.callbacks.console(f"Model: {model_label}\n")
        naming = runner._naming_for_file(
            state.audio_file,
            export_path=self.export_path,
            file_index=state.file_num,
            file_total=state.total_files,
            model_label=model_label,
        )
        if naming.export_directory != self.export_path:
            os.makedirs(naming.export_directory, exist_ok=True)
        state.scratch["stem_parts"] = {}
        state.scratch["stem_paths"] = {}
        return naming.track_base, naming.export_directory

    def extra_process_data(self, runner: Any, state: FileState, model: Any) -> dict:
        return {"is_ensemble_master": False, "is_4_stem_ensemble": False}

    def after_chunk(
        self,
        runner: Any,
        state: FileState,
        model: Any,
        stems: dict,
        paths: dict,
        chunked: bool,
    ) -> None:
        if not chunked:
            return
        _collect_stem_levels(runner, state)
        parts = state.scratch["stem_parts"]
        stored_paths = state.scratch["stem_paths"]
        for stem_tag, arr in stems.items():
            parts.setdefault(stem_tag, []).append(arr)
            if stem_tag in paths:
                stored_paths[stem_tag] = paths[stem_tag]

    def after_model(self, runner: Any, state: FileState, model: Any) -> None:
        from core.audio_chunking import join_chunk_stems

        parts = state.scratch.get("stem_parts") or {}
        if not (state.chunked and parts):
            return
        state.callbacks.report_phase(ProcessingPhase.JOINING)
        gain = _resolve_stem_gain(state)
        final_stems = {
            stem: scale_audio(join_chunk_stems(chunk_parts, state.chunks), gain)
            for stem, chunk_parts in parts.items()
        }
        state.callbacks.report_phase(ProcessingPhase.SAVING)
        _write_captured_stems(
            final_stems,
            state.scratch["stem_paths"],
            is_normalization=bool(runner.settings.process.normalization),
            amplification_threshold=self.amp_threshold,
            wav_type_set=resolve_wav_type_set(runner.settings),
            save_format_name=runner.settings.process.save_format.value,
            mp3_bit_set=runner.settings.process.mp3_bitrate,
            flac_bit_set=runner.settings.process.flac_bit_depth,
            opus_bit_set=runner.settings.process.opus_bitrate,
            prevent_clipping=_prevents_clipping(runner.settings),
        )

    def after_file(self, runner: Any, state: FileState) -> None:
        return


class _EnsembleRunHooks:
    """Ensemble member naming, salvage, and combine for :func:`run_models_on_files`."""

    process_kind = "ensemble"

    def __init__(self, ensemble: Ensembler, is_multi_stem: bool) -> None:
        self.ensemble = ensemble
        self.export_path = ensemble.ensemble_folder_name
        self.is_multi_stem = is_multi_stem

    def before_file(self, runner: Any, state: FileState) -> None:
        self.ensemble.reset_member_identities()
        state.scratch["ensemble_stem_arrays"] = {}
        state.scratch["ensemble_stem_paths"] = {}
        state.scratch["ensemble_stems"] = {}
        state.scratch["ensemble_contributors"] = {}
        runner._ensemble_salvage_members = []
        final_naming = runner._naming_for_file(
            state.audio_file,
            export_path=self.export_path,
            file_index=state.file_num,
            file_total=state.total_files,
            ensemble_label=self.ensemble.append_ensemble_label,
            force_ensemble_label=True,
        )
        state.scratch["ensemble_final_base"] = final_naming.track_base

    def export_and_base(self, runner: Any, state: FileState, model: Any) -> tuple[str, str]:
        model_label = _model_output_label(model)
        state.callbacks.console(
            f"\nModel {state.progress_ctx['model_num']}/{state.model_count} — {model_label}\n"
        )
        member_naming = runner._ensemble_member_naming_for_file(
            state.audio_file,
            export_path=self.export_path,
            file_index=state.file_num,
            file_total=state.total_files,
            model_label=model_label,
        )
        state.scratch["member_stem_parts"] = {}
        state.scratch["member_paths"] = {}
        state.scratch["last_member_stems"] = {}
        state.scratch["audio_file_base"] = member_naming.track_base
        state.scratch["model_label"] = model_label
        return member_naming.track_base, self.export_path

    def extra_process_data(self, runner: Any, state: FileState, model: Any) -> dict:
        return {
            "is_ensemble_master": True,
            "is_4_stem_ensemble": self.is_multi_stem,
            "is_save_all_outputs_ensemble": bool(runner.settings.ensemble.save_all_outputs),
        }

    def after_chunk(
        self,
        runner: Any,
        state: FileState,
        model: Any,
        stems: dict,
        paths: dict,
        chunked: bool,
    ) -> None:
        scratch = state.scratch
        scratch["last_member_stems"] = stems
        planned = planned_ensemble_stems(model)
        member_id = str(
            getattr(model, "canonical_id", "")
            or getattr(model, "model_and_process_tag", "")
            or id(model)
        )
        scratch.setdefault("ensemble_member_routes", {})[member_id] = run_export_routes(model)
        for collected in planned.values():
            scratch["ensemble_stems"][collected.group_key] = collected
            scratch["ensemble_contributors"].setdefault(collected.group_key, set()).add(member_id)

        for tag, path in paths.items():
            collected = planned.get(tag)
            if collected is None:
                continue
            key = collected.group_key
            scratch["member_paths"][key] = path
            self.ensemble.remember_member(str(getattr(model, "canonical_id", "") or ""), path=path)
            if os.path.isfile(path):
                retained = scratch["ensemble_stem_paths"].setdefault(key, [])
                if path not in retained:
                    retained.append(path)

        def collect(tag: str, value: Any) -> None:
            collected = planned.get(tag)
            if collected is None:
                return
            scratch["ensemble_stem_arrays"].setdefault(collected.group_key, []).append(value)
            self.ensemble.remember_member(
                str(getattr(model, "canonical_id", "") or ""), array=value
            )

        if chunked:
            _collect_stem_levels(runner, state)
            for stem_tag, arr in stems.items():
                collected = planned.get(stem_tag)
                if collected is not None:
                    scratch["member_stem_parts"].setdefault(collected, []).append(arr)
            return
        for stem_tag, arr in stems.items():
            collect(stem_tag, arr)

    def after_model(self, runner: Any, state: FileState, model: Any) -> None:
        from core.audio_chunking import join_chunk_stems

        scratch = state.scratch
        salvage_arrays: dict = {}
        if state.chunked:
            state.callbacks.report_phase(ProcessingPhase.JOINING)
            gain = _resolve_stem_gain(state)
            for collected, parts in scratch["member_stem_parts"].items():
                concat = scale_audio(join_chunk_stems(parts, state.chunks), gain)
                scratch["ensemble_stem_arrays"].setdefault(collected.group_key, []).append(concat)
                self.ensemble.remember_member(
                    str(getattr(model, "canonical_id", "") or ""), array=concat
                )
                salvage_arrays[collected.group_key] = concat
            if runner.settings.ensemble.save_all_outputs and salvage_arrays:
                state.callbacks.report_phase(ProcessingPhase.SAVING)
                _write_captured_stems(
                    salvage_arrays,
                    scratch["member_paths"],
                    is_normalization=bool(runner.settings.process.normalization),
                    amplification_threshold=float(
                        runner.settings.process.amplification_threshold or 0.0
                    ),
                    wav_type_set=resolve_wav_type_set(runner.settings),
                    save_format_name=WAV,
                    mp3_bit_set=runner.settings.process.mp3_bitrate,
                    flac_bit_set=runner.settings.process.flac_bit_depth,
                    opus_bit_set=runner.settings.process.opus_bitrate,
                    prevent_clipping=_prevents_clipping(runner.settings),
                )
                for key, path in scratch["member_paths"].items():
                    if os.path.isfile(path):
                        scratch["ensemble_stem_paths"].setdefault(key, []).append(path)
        else:
            for tag, arr in scratch["last_member_stems"].items():
                collected = planned_ensemble_stems(model).get(tag)
                if collected is not None:
                    salvage_arrays[collected.group_key] = arr
        runner._ensemble_salvage_members.append(
            {
                "arrays": salvage_arrays,
                "paths": scratch["member_paths"],
                "audio_file_base": scratch["audio_file_base"],
                "model_label": scratch["model_label"],
            }
        )

    def after_file(self, runner: Any, state: FileState) -> None:
        callbacks = state.callbacks
        callbacks.report_phase(ProcessingPhase.COMBINING)
        callbacks.console("\nEnsembling outputs...")
        combine_started = time.perf_counter()
        ensemble_stem_arrays = state.scratch["ensemble_stem_arrays"]
        ensemble_stem_paths = state.scratch.get("ensemble_stem_paths", {})
        ensemble_final_base = state.scratch["ensemble_final_base"]
        export_path = self.export_path
        pair_roles = tuple(stem.role for stem in self.ensemble.pair_stems)
        plan = None
        if (
            not self.is_multi_stem
            and runner.settings.ensemble.derive_complement_from_mix
            and len(pair_roles) == 2
            and all(isinstance(role, StemRoleId) for role in pair_roles)
        ):
            plan = resolve_pair_consistent_plan(
                cast(tuple[StemRoleId, StemRoleId], pair_roles),
                tuple(state.scratch.get("ensemble_member_routes", {}).values()),
            )
        combine_steps: List[tuple] = []
        if plan is not None:
            focus = str(runner.settings.process.stem_focus or "")
            output_stems = _filter_final_collected_stems(
                list(self.ensemble.pair_stems), focus, runner.settings.ensemble.stems_selected
            )
            stacked = next(
                stem for stem in self.ensemble.pair_stems if stem.role == plan.stacked_role
            )
            leftover = next(
                stem for stem in self.ensemble.pair_stems if stem.role == plan.leftover_role
            )
            writes: List[tuple[CollectedStem, Any]] = []
            if stacked in output_stems or leftover in output_stems:
                combined = self.ensemble.combine_stem_waveforms(
                    stacked,
                    is_multi_stem=self.is_multi_stem,
                    stem_arrays=ensemble_stem_arrays,
                    stem_paths=ensemble_stem_paths,
                    algorithm=self.ensemble.primary_algorithm,
                )
                if stacked in output_stems:
                    writes.append((stacked, combined))
                if leftover in output_stems:
                    writes.append(
                        (
                            leftover,
                            self.ensemble.mix_residual(
                                state.decoded_mix,
                                combined,
                                invert_spec=runner.settings.mdx.is_invert_spec,
                            ),
                        )
                    )
            combine_steps = writes
        elif self.is_multi_stem:
            contributors = state.scratch["ensemble_contributors"]
            collected_stems = state.scratch["ensemble_stems"]
            output_stems = [
                collected
                for key, collected in collected_stems.items()
                if len(contributors.get(key, ())) >= 2
            ]
            if not output_stems:
                raise RuntimeError("Ensemble has no viable stems with at least two contributors")
            focus = str(runner.settings.process.stem_focus or "")
            output_stems = _filter_final_collected_stems(
                output_stems, focus, runner.settings.ensemble.stems_selected
            )
            combine_steps = [(collected, {}) for collected in output_stems]
        else:
            pair_stems = list(self.ensemble.pair_stems)
            focus = str(runner.settings.process.stem_focus or "")
            pair_stems = _filter_final_collected_stems(
                pair_stems, focus, runner.settings.ensemble.stems_selected
            )
            combine_steps = [(collected, {}) for collected in pair_stems]

        combine_total = max(1, len(combine_steps))
        combine_start = state.progress_sink.fraction
        combine_end = state.file_num / max(1, state.total_files)
        total_count = max(1, runner.true_model_count * state.total_files)
        for combine_idx, (stem_name, payload) in enumerate(combine_steps):
            # Publish the current output before blocking combine/export work.
            callbacks.progress(
                state.progress_sink.fraction,
                local_step=combine_progress_local_step(combine_idx, combine_total),
                pass_index=total_count,
                pass_total=total_count,
                combine_index=combine_idx + 1,
                combine_total=combine_total,
                detail=f"Combining {combine_idx + 1}/{combine_total}",
                phase=ProcessingPhase.SAVING if plan is not None else ProcessingPhase.COMBINING,
            )
            if plan is not None:
                callbacks.report_phase(ProcessingPhase.SAVING)
                self.ensemble.write_stem_waveform(ensemble_final_base, stem_name, payload)
            else:
                self.ensemble.ensemble_outputs(
                    ensemble_final_base,
                    export_path,
                    stem_name,
                    stem_arrays=ensemble_stem_arrays,
                    stem_paths=ensemble_stem_paths,
                    is_multi_stem=self.is_multi_stem,
                    report_phase=callbacks.report_phase,
                    **payload,
                )
            span = max(combine_end - combine_start, 0.0)
            fraction = combine_start + span * ((combine_idx + 1) / combine_total)
            local_step = combine_progress_local_step(combine_idx, combine_total)
            state.progress_sink.fraction = fraction
            callbacks.progress(
                fraction,
                local_step=local_step,
                pass_index=total_count,
                pass_total=total_count,
                combine_index=combine_idx + 1,
                combine_total=combine_total,
                detail=f"Combining {combine_idx + 1}/{combine_total}",
            )

        if plan is not None and ensemble_stem_paths:
            published: list[str] = []
            seen: set[str] = set()
            for paths in ensemble_stem_paths.values():
                for path in paths:
                    if path in seen or not os.path.isfile(path):
                        continue
                    seen.add(path)
                    published.append(path)
            self.ensemble.publish_member_files(published)

        debug_elapsed("worker", "ensemble combine", combine_started)
        callbacks.console(" Done!\n")
