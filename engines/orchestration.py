from __future__ import annotations

import os
import typing
from typing import TYPE_CHECKING, Any

from bundled.constants import *
from core.debug_log import trace_phase
from core.processing_phase import ProcessingPhase
from ml import spec_utils

from . import separator_factory
from .mix import gather_sources

if TYPE_CHECKING:
    from core.model_config import ModelConfig


def _run_seperator(seperator: typing.Any) -> Any:
    from core.separator_run import run_separate_pass

    return run_separate_pass(seperator)


def process_secondary_model(
    secondary_model: ModelConfig,
    process_data: typing.Any,
    main_model_primary_stem_4_stem: typing.Any = None,
    is_source_load: typing.Any = False,
    main_process_method: typing.Any = None,
    is_pre_proc_model: typing.Any = False,
    is_return_dual: typing.Any = True,
    main_model_primary: typing.Any = None,
) -> Any:
    with trace_phase(
        "separate",
        "secondary_model",
        model=(
            getattr(secondary_model, "model_display_label", None)
            or getattr(secondary_model, "model_name", None)
            or secondary_model.model_basename
        ),
        method=secondary_model.process_method,
    ):
        if not is_pre_proc_model:
            process_iteration = process_data.process_iteration
            process_iteration()

        if getattr(process_data, "report_phase", None) is not None:
            process_data.report_phase(
                ProcessingPhase.LOADING_PREPROCESS
                if is_pre_proc_model
                else ProcessingPhase.LOADING_SECONDARY
            )
        seperator = separator_factory.build_seperator(
            secondary_model,
            process_data,
            main_model_primary_stem_4_stem=main_model_primary_stem_4_stem,
            main_process_method=main_process_method,
            is_return_dual=is_return_dual,
            main_model_primary=main_model_primary,
        )
        secondary_sources = _run_seperator(seperator)

        if type(secondary_sources) is dict and not is_source_load and not is_pre_proc_model:
            primary_stem = str(secondary_model.primary_model_primary_stem or "")
            return gather_sources(primary_stem, secondary_stem(primary_stem), secondary_sources)
        return secondary_sources


def process_chain_model(
    secondary_model: ModelConfig,
    process_data: typing.Any,
    vocal_stem_path: typing.Any,
    master_vocal_source: typing.Any,
    master_inst_source: typing.Any = None,
    *,
    vocal_stem_base: str | None = None,
    capture_into: Any = None,
):
    """Run the vocal splitter on a finished vocal stem.

    While a long file is processed in chunks the splitter buffers its outputs
    instead of writing them; ``capture_into`` is the parent separator whose
    buffers the run collects, so they are handed over to it.
    """
    process_iteration = process_data.process_iteration
    process_iteration()

    if secondary_model.bv_model_rebalance:
        vocal_source = spec_utils.reduce_mix_bv(
            master_inst_source,
            master_vocal_source,
            reduction_rate=secondary_model.bv_model_rebalance,
        )
    else:
        vocal_source = master_vocal_source

    if vocal_stem_base is not None:
        vocal_base = vocal_stem_base
    elif vocal_stem_path:
        vocal_base = os.path.splitext(os.path.basename(vocal_stem_path))[0]
    else:
        vocal_base = "audio"
    vocal_stem_path = [vocal_source, vocal_base]

    if getattr(process_data, "report_phase", None) is not None:
        process_data.report_phase(ProcessingPhase.LOADING_SPLITTER)
    seperator = separator_factory.build_seperator(
        secondary_model,
        process_data,
        vocal_stem_path=vocal_stem_path,
        master_inst_source=master_inst_source,
        master_vocal_source=master_vocal_source,
    )
    secondary_sources = _run_seperator(seperator)

    if capture_into is not None and getattr(process_data, "capture_stems_only", False):
        for tag, source in seperator._ensemble_stem_buffers.items():
            # Prefixed: the parent may emit a stem with the same tag.
            key = f"vocal_split:{tag}"
            capture_into._ensemble_stem_buffers[key] = source
            capture_into._ensemble_stem_paths[key] = seperator._ensemble_stem_paths[tag]

    if type(secondary_sources) is dict:
        return secondary_sources
    return None
