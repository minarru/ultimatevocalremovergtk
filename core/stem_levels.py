"""Post-separation stem level helpers (match mix / prevent PCM clipping)."""

from __future__ import annotations

import typing
from dataclasses import dataclass
from typing import Dict, List, Mapping, MutableMapping, Optional, Tuple

import numpy as np

_GAIN_EPS = 1e-12
_GAIN_REPORT_TOL = 1e-3
# Samples per block when accumulating float32 stems in float64.
_DOT_BLOCK = 1 << 16


def peak_amplitude(audio: typing.Any) -> float:
    """Largest absolute sample value, without allocating ``abs(audio)``."""
    arr = np.asarray(audio)
    if not arr.size:
        return 0.0
    return float(max(arr.max(), -arr.min()))


def _dot64(a: np.ndarray, b: np.ndarray) -> float:
    """``dot(a, b)`` accumulated in float64 over bounded blocks.

    A float32 BLAS dot accumulates in float32; converting whole stems to
    float64 instead would copy each of them at double size.
    """
    total = 0.0
    for start in range(0, a.shape[-1], _DOT_BLOCK):
        end = start + _DOT_BLOCK
        total += float(
            np.vdot(
                a[..., start:end].astype(np.float64, copy=False),
                b[..., start:end].astype(np.float64, copy=False),
            )
        )
    return total


def match_gain_to_mix(summed: np.ndarray, mix: np.ndarray) -> float:
    """Least-squares gain ``g`` minimizing ``||g * summed - mix||``."""
    summed_a = np.asarray(summed)
    mix_a = np.asarray(mix)
    n = min(summed_a.shape[-1], mix_a.shape[-1])
    if n <= 0:
        return 1.0
    summed_a = summed_a[..., :n]
    mix_a = mix_a[..., :n]
    denom = _dot64(summed_a, summed_a)
    if denom <= _GAIN_EPS:
        return 1.0
    return _dot64(summed_a, mix_a) / denom


def peak_limit_gain(audio_arrays: Mapping[str, np.ndarray], *, peak_limit: float = 1.0) -> float:
    """Shared scale so every array's peak is at most ``peak_limit``."""
    if peak_limit <= 0:
        return 1.0
    peak = 0.0
    for audio in audio_arrays.values():
        peak = max(peak, peak_amplitude(audio))
    if peak <= peak_limit or peak <= _GAIN_EPS:
        return 1.0
    return float(peak_limit / peak)


def scale_audio(audio: np.ndarray, gain: float) -> np.ndarray:
    if abs(gain - 1.0) <= _GAIN_EPS:
        return audio
    arr = np.asarray(audio)
    if not np.issubdtype(arr.dtype, np.floating):
        arr = arr.astype(np.float64)
    # Keep float32 stems float32; a float64 result doubles every stem.
    return arr * arr.dtype.type(gain)


def apply_stem_level_options(
    stems: Mapping[str, np.ndarray],
    mix: Optional[np.ndarray],
    *,
    match_mix_level: bool = False,
    prevent_export_clipping: bool = False,
    peak_limit: float = 1.0,
) -> Tuple[Dict[str, np.ndarray], List[str]]:
    """Apply optional level fixes to a multi-stem dict.

    ``match_mix_level`` scales every stem by one gain so their sum best-matches
    ``mix``. ``prevent_export_clipping`` then applies one shared scale so no
    stem exceeds ``peak_limit`` (avoids hard PCM clipping on write).
    """
    if not stems:
        return {}, []

    adjusted: Dict[str, np.ndarray] = {key: np.asarray(value) for key, value in stems.items()}
    messages: List[str] = []

    if match_mix_level and mix is not None and len(adjusted) >= 2:
        lengths = [int(np.asarray(v).shape[-1]) for v in adjusted.values() if np.asarray(v).size]
        n = min(lengths) if lengths else 0
        n = min(n, int(np.asarray(mix).shape[-1])) if n else 0
        if n > 0:
            summed = None
            for value in adjusted.values():
                piece = np.asarray(value)[..., :n]
                summed = piece if summed is None else summed + piece
            assert summed is not None
            gain = match_gain_to_mix(summed, mix)
            if abs(gain - 1.0) > _GAIN_REPORT_TOL:
                adjusted = {key: scale_audio(value, gain) for key, value in adjusted.items()}
                messages.append(f"Matched stem levels to mix (gain ×{gain:.3f})")

    if prevent_export_clipping:
        gain = peak_limit_gain(adjusted, peak_limit=peak_limit)
        if abs(gain - 1.0) > _GAIN_REPORT_TOL:
            adjusted = {key: scale_audio(value, gain) for key, value in adjusted.items()}
            messages.append(f"Scaled stems to prevent export clipping (gain ×{gain:.3f})")

    return adjusted, messages


@dataclass(frozen=True)
class StemLevelStats:
    """What :func:`apply_stem_level_options` needs, measured one chunk at a time.

    Chunks of one track must share a gain, or the level jumps at every join. Each
    chunk is measured, the measurements are merged, and the gain is applied to
    the joined stems.
    """

    match_mix: bool = False
    prevent: bool = False
    mix_dot: float = 0.0
    energy: float = 0.0
    peak: float = 0.0

    @classmethod
    def measure(
        cls,
        stems: Mapping[str, np.ndarray],
        mix: Optional[np.ndarray],
        *,
        match_mix: bool,
        prevent: bool,
    ) -> StemLevelStats:
        arrays = [np.asarray(value) for value in stems.values()]
        mix_dot = energy = 0.0
        if match_mix and mix is not None and len(arrays) >= 2:
            mix_a = np.asarray(mix)
            n = min(mix_a.shape[-1], *(arr.shape[-1] for arr in arrays))
            summed = arrays[0][..., :n]
            for arr in arrays[1:]:
                summed = summed + arr[..., :n]
            mix_dot = _dot64(summed, mix_a[..., :n])
            energy = _dot64(summed, summed)
        peak = max((peak_amplitude(arr) for arr in arrays), default=0.0) if prevent else 0.0
        return cls(match_mix, prevent, mix_dot, energy, peak)

    def merged(self, other: StemLevelStats) -> StemLevelStats:
        return StemLevelStats(
            self.match_mix or other.match_mix,
            self.prevent or other.prevent,
            self.mix_dot + other.mix_dot,
            self.energy + other.energy,
            max(self.peak, other.peak),
        )

    def resolve(self, *, peak_limit: float = 1.0) -> Tuple[float, List[str]]:
        """Track-wide gain and its console messages, as for an unchunked run."""
        gain = 1.0
        messages: List[str] = []
        if self.match_mix and self.energy > _GAIN_EPS:
            matched = self.mix_dot / self.energy
            if abs(matched - 1.0) > _GAIN_REPORT_TOL:
                gain = matched
                messages.append(f"Matched stem levels to mix (gain ×{matched:.3f})")
        peak = self.peak * abs(gain)
        if self.prevent and peak > peak_limit:
            limit = peak_limit / peak
            if abs(limit - 1.0) > _GAIN_REPORT_TOL:
                gain *= limit
                messages.append(f"Scaled stems to prevent export clipping (gain ×{limit:.3f})")
        return gain, messages


def scale_to_peak_limit(audio: np.ndarray, *, peak_limit: float = 1.0) -> Tuple[np.ndarray, float]:
    """Scale a single buffer so its peak is at most ``peak_limit``."""
    gain = peak_limit_gain({"_": audio}, peak_limit=peak_limit)
    return scale_audio(audio, gain), gain


_FLOAT_WAV_TYPES = frozenset({"FLOAT", "DOUBLE", "32-bit Float", "64-bit Float"})


def export_format_can_clip(
    save_format: str,
    wav_type_set: str,
) -> bool:
    """True when the configured export format cannot store peaks above 1.0.

    ``wav_type_set`` is normally the libsndfile subtype from
    ``resolve_wav_type_set`` ("FLOAT", "DOUBLE", "PCM_24"); the settings labels
    are accepted as well.
    """
    fmt = (save_format or "").upper()
    if fmt in {"FLAC", "MP3", "OPUS"}:
        return True
    if fmt == "WAV":
        return wav_type_set not in _FLOAT_WAV_TYPES
    return True


def update_stem_mapping(
    target: MutableMapping[str, np.ndarray],
    updated: Mapping[str, np.ndarray],
) -> None:
    for key, value in updated.items():
        target[key] = value
