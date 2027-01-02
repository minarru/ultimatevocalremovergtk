"""Whole-file time slicing and crossfade concat for long-audio runs."""

from __future__ import annotations

from typing import List, Sequence, Tuple, Union

import numpy as np

DEFAULT_SAMPLE_RATE = 44100
_FADE_BLOCK = 1 << 16


def clamp_overlap_seconds(chunk_seconds: float, overlap_seconds: float) -> float:
    """Return a non-negative overlap strictly less than half the chunk length."""
    try:
        chunk = float(chunk_seconds)
    except (TypeError, ValueError):
        chunk = 0.0
    try:
        overlap = float(overlap_seconds)
    except (TypeError, ValueError):
        overlap = 0.0
    if chunk <= 0:
        return 0.0
    return max(0.0, min(overlap, chunk * 0.5 - 1e-6))


def chunk_bounds_for_samples(
    total_samples: int,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    chunk_seconds: float,
    overlap_seconds: float = 0.0,
) -> List[Tuple[int, int]]:
    """Return ``(start, end)`` sample windows matching :func:`slice_mix`.

    When ``chunk_seconds`` is ``<= 0`` or the mix fits in one chunk, returns a
    single window covering ``[0, total_samples]``.
    """
    total = int(total_samples)
    if total <= 0:
        return [(0, 0)]

    try:
        chunk_s = float(chunk_seconds)
    except (TypeError, ValueError):
        chunk_s = 0.0
    if chunk_s <= 0:
        return [(0, total)]

    chunk_samples = max(1, int(round(chunk_s * sample_rate)))
    if total <= chunk_samples:
        return [(0, total)]

    overlap_s = clamp_overlap_seconds(chunk_s, overlap_seconds)
    overlap_samples = max(0, int(round(overlap_s * sample_rate)))
    if overlap_samples >= chunk_samples:
        overlap_samples = max(0, chunk_samples // 2)
    step = max(1, chunk_samples - overlap_samples)

    bounds: List[Tuple[int, int]] = []
    start = 0
    while start < total:
        end = min(total, start + chunk_samples)
        if end - start < chunk_samples and bounds:
            # Final short remainder: pull a full window ending at ``total``.
            start = max(0, total - chunk_samples)
            end = total
            bounds.append((start, end))
            break
        bounds.append((start, end))
        if end >= total:
            break
        start += step
    return bounds


def chunk_count_for_samples(
    total_samples: int,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    chunk_seconds: float,
    overlap_seconds: float = 0.0,
) -> int:
    """Number of windows :func:`slice_mix` would emit for ``total_samples``."""
    return len(
        chunk_bounds_for_samples(
            total_samples,
            sample_rate=sample_rate,
            chunk_seconds=chunk_seconds,
            overlap_seconds=overlap_seconds,
        )
    )


def slice_mix(
    mix: np.ndarray,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    chunk_seconds: float,
    overlap_seconds: float = 0.0,
) -> List[Tuple[int, int, np.ndarray]]:
    """Split a channel-first mix into overlapping wall-clock chunks.

    Returns a list of ``(start_sample, end_sample, chunk_array)``. When
    ``chunk_seconds`` is ``<= 0`` or the mix fits in one chunk, returns a single
    entry covering the full mix. Chunks are views of the mix, not copies: the
    run loop keeps the decoded mix alive for the whole file, and engines treat
    their input as read-only (unchunked runs already share one mix across models).
    """
    audio = np.asarray(mix)
    if audio.ndim == 1:
        audio = np.asfortranarray([audio, audio])
    if audio.shape[0] > audio.shape[1] and audio.shape[0] != 2:
        # Time-major fallback → channel-first.
        audio = audio.T
    total = int(audio.shape[1])
    bounds = chunk_bounds_for_samples(
        total,
        sample_rate=sample_rate,
        chunk_seconds=chunk_seconds,
        overlap_seconds=overlap_seconds,
    )
    if len(bounds) == 1:
        start, end = bounds[0]
        return [(start, end, audio)]
    return [(start, end, audio[:, start:end]) for start, end in bounds]


def concat_stems(
    parts: Sequence[np.ndarray],
    *,
    overlap_samples: Union[int, Sequence[int]] = 0,
) -> np.ndarray:
    """Concatenate channel-first stem chunks with a linear crossfade on overlap.

    ``overlap_samples`` is either a single count applied to every join, or a
    sequence with one entry per join (``len(parts) - 1``). A sequence is
    required when chunk boundaries are unevenly spaced — e.g. ``slice_mix``
    pulls the final chunk back to end exactly at the mix length, so the last
    join's actual overlap differs from the configured overlap used elsewhere.
    Use :func:`overlaps_for_chunks` to derive it from ``slice_mix`` output.
    """
    if not parts:
        raise ValueError("concat_stems requires at least one part")
    arrays = [np.asarray(part) for part in parts]
    if len(arrays) == 1:
        return arrays[0]

    if isinstance(overlap_samples, (int, np.integer)):
        overlaps = [max(0, int(overlap_samples))] * (len(arrays) - 1)
    else:
        overlaps = [max(0, int(v)) for v in overlap_samples]
        if len(overlaps) != len(arrays) - 1:
            raise ValueError("overlap_samples sequence must have len(parts) - 1 entries")

    # Fill one output of the parts' own dtype. Joining pairwise re-copied the
    # whole accumulated stem at every join, and the float64 fade promoted
    # float32 stems to float64; the fade itself still runs in float64.
    lengths = [part.shape[1] for part in arrays]
    effective: list[int] = []
    joined = lengths[0]
    for length, ov in zip(lengths[1:], overlaps, strict=True):
        eff = min(ov, joined, length) if ov > 0 else 0
        effective.append(eff)
        joined += length - eff
    out = np.empty((arrays[0].shape[0], joined), dtype=np.result_type(*arrays))
    out[:, : lengths[0]] = arrays[0]
    pos = lengths[0]
    for part, ov in zip(arrays[1:], effective, strict=True):
        if ov:
            # The final join can overlap by most of a chunk (slice_mix pulls the
            # last window back to the end), so blend in bounded blocks.
            fade_out = np.linspace(1.0, 0.0, ov, dtype=np.float64)
            for start in range(0, ov, _FADE_BLOCK):
                end = min(ov, start + _FADE_BLOCK)
                fade = fade_out[start:end]
                region = out[:, pos - ov + start : pos - ov + end]
                region[...] = region * fade + part[:, start:end] * (1.0 - fade)
        tail = part.shape[1] - ov
        out[:, pos : pos + tail] = part[:, ov:]
        pos += tail
    return out


def join_chunk_stems(
    parts: Sequence[np.ndarray], chunks: Sequence[Tuple[int, int, np.ndarray]]
) -> np.ndarray:
    """Join one stem's export-shaped ``(samples, channels)`` parts, one per chunk.

    Engines hand the writer samples-first arrays, while :func:`concat_stems`
    joins channel-first ones. A part can also end early (VR's inverse STFT drops
    the last partial hop), so each is fitted to its chunk first; otherwise every
    later chunk would land early on the timeline.
    """
    fitted: List[np.ndarray] = []
    for part, (start, end, _mix) in zip(parts, chunks, strict=True):
        stem = np.asarray(part).T[:, : end - start]
        missing = (end - start) - stem.shape[1]
        if missing > 0:
            stem = np.pad(stem, ((0, 0), (0, missing)))
        fitted.append(stem)
    return concat_stems(fitted, overlap_samples=overlaps_for_chunks(chunks)).T


def overlaps_for_chunks(chunks: Sequence[Tuple[int, int, np.ndarray]]) -> List[int]:
    """Actual per-join sample overlap between consecutive ``slice_mix`` chunks.

    Regular joins overlap by the configured ``overlap_seconds``, but the
    final join can differ because ``slice_mix`` pulls the last chunk's start
    back so it ends exactly at the mix length. Deriving overlap directly from
    each chunk's ``(start, end)`` keeps every join correct regardless.
    """
    return [max(0, chunks[i][1] - chunks[i + 1][0]) for i in range(len(chunks) - 1)]


def overlap_samples_for(
    *,
    sample_rate: int,
    chunk_seconds: float,
    overlap_seconds: float,
) -> int:
    """Sample count used for concat crossfade given the active chunk settings."""
    overlap_s = clamp_overlap_seconds(chunk_seconds, overlap_seconds)
    return max(0, int(round(overlap_s * sample_rate)))
