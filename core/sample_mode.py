"""Sample-clip generation when model sample mode is enabled."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from typing import Callable, Iterable, List, Mapping, Optional, Sequence

from . import paths
from .debug_log import debug
from .settings import Settings

FallbackCallback = Callable[[str, Exception], None]

#: Bounds for one input's sample length, matching the Preferences sample duration.
SAMPLE_LENGTH_MIN = 5.0
SAMPLE_LENGTH_MAX = 120.0

#: Cached clips no run has used for this long are deleted.
SAMPLE_CLIP_MAX_AGE_SECONDS = 7 * 24 * 60 * 60

# Files this module writes: published clips, and temporaries a killed run left behind.
# Clips from before the "v2" names kept the input's own extension.
_CLIP_NAME = re.compile(
    r".*_[0-9.]+s_(?:v2_[0-9a-f]{12}\.wav|[0-9a-f]{12}(?:\.[^.]*)?)|\.sample-.*\.wav", re.DOTALL
)


def sample_start(starts: Mapping[str, float], path: str) -> float:
    """Seconds into ``path`` where its sample starts; 0.0 when none was chosen."""
    return max(0.0, float(starts.get(os.path.abspath(path), 0.0)))


def fitted_sample_start(start: float, duration: float, total: float | None) -> float:
    """Pull ``start`` back so ``duration`` seconds still fit when the length is known.

    An unknown length leaves ``start`` unchanged. The trim dialog and sample-clip
    generation both use this, so the range on screen is the range that is processed.
    """
    start = max(0.0, float(start))
    if total is None or duration <= 0:
        return start
    return min(start, max(0.0, float(total) - duration))


def sample_length(lengths: Mapping[str, float], path: str, default: float) -> float:
    """Seconds ``path``'s sample lasts; ``default`` when none was chosen for it."""
    length = lengths.get(os.path.abspath(path))
    return float(length) if length is not None and length > 0 else float(default)


def has_custom_range(
    starts: Mapping[str, float], lengths: Mapping[str, float], paths: Iterable[str]
) -> bool:
    """Whether any of ``paths`` has its own sample start or length."""
    return any(sample_start(starts, path) > 0 or os.path.abspath(path) in lengths for path in paths)


def prune_per_input(values: Mapping[str, float], paths: Iterable[str]) -> dict[str, float]:
    """Only the entries of ``paths``; files no longer in the input list are dropped."""
    keep = {os.path.abspath(path) for path in paths}
    return {path: value for path, value in values.items() if path in keep}


def seconds_text(seconds: float) -> str:
    """``30`` for whole seconds, ``12.5`` otherwise."""
    return f"{seconds:.3f}".rstrip("0").rstrip(".")


def _clip_cache_path(source: str, duration: float, start: float = 0.0) -> str:
    base = os.path.basename(source)
    length = seconds_text(duration)
    key = f"{source}:{length}" if start == 0 else f"{source}:{length}:{start:.3f}"
    try:
        # A file replaced under the same name must not reuse the old file's clip.
        stat = os.stat(source)
        key += f":{stat.st_mtime_ns}:{stat.st_size}"
    except OSError:
        pass
    digest = hashlib.md5(key.encode(), usedforsecurity=False).hexdigest()[:12]
    stem, _ext = os.path.splitext(base)
    return os.path.join(paths.SAMPLE_CLIP_PATH, f"{stem}_{length}s_v2_{digest}.wav")


def cleanup_stale_sample_clips() -> int:
    """Delete cached clips unused for a week; returns how many were removed.

    Only files named like this module's own clips are touched.
    """
    cutoff = time.time() - SAMPLE_CLIP_MAX_AGE_SECONDS
    removed = 0
    try:
        names = os.listdir(paths.SAMPLE_CLIP_PATH)
    except OSError:
        return 0
    for name in names:
        if _CLIP_NAME.fullmatch(name) is None:
            continue
        path = os.path.join(paths.SAMPLE_CLIP_PATH, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
                removed += 1
        except OSError:
            pass
    return removed


def _mark_used(clip_path: str) -> None:
    """Restart a reused clip's expiry, which counts from its modification time."""
    try:
        os.utime(clip_path)
    except OSError:
        pass


def prepare_input_paths(
    settings: Settings,
    input_paths: Sequence[str],
    *,
    on_fallback: Optional[FallbackCallback] = None,
) -> List[str]:
    """Return paths to process, using cached sample clips when sample mode is on.

    When clip generation fails for a file, the original path is used and
    ``on_fallback`` is invoked (if provided) so callers can surface the
    fallback instead of silently turning a preview into a full-length run.
    """
    if not settings.process.sample_mode:
        return list(input_paths)

    default = max(1, int(settings.process.sample_mode_duration or 30))
    os.makedirs(paths.SAMPLE_CLIP_PATH, exist_ok=True)

    prepared: List[str] = []
    for path in input_paths:
        if not os.path.isfile(path):
            prepared.append(path)
            continue

        duration = max(1.0, sample_length(settings.process.sample_lengths, path, default))
        start = sample_start(settings.process.sample_starts, path)
        if start > 0:
            from .audio_probe import audio_duration_seconds

            start = fitted_sample_start(start, duration, audio_duration_seconds(path))

        clip_path = _clip_cache_path(path, duration, start)
        if os.path.isfile(clip_path):
            debug(
                "model",
                f"sample clip cache hit file={os.path.basename(path)!r} start={start:.3f}s",
            )
            _mark_used(clip_path)
            prepared.append(clip_path)
            continue

        debug(
            "model",
            f"sample clip generating file={os.path.basename(path)!r} "
            f"duration={seconds_text(duration)}s start={start:.3f}s",
        )
        temporary_path: str | None = None
        try:
            import soundfile as sf

            from .audio_decode import load_audio

            audio, sr = load_audio(path, duration=duration, offset=start)
            with tempfile.NamedTemporaryFile(
                dir=paths.SAMPLE_CLIP_PATH, prefix=".sample-", suffix=".wav", delete=False
            ) as temporary:
                temporary_path = temporary.name
            sf.write(temporary_path, audio.T, int(sr), format="WAV", subtype="FLOAT")
            os.replace(temporary_path, clip_path)
            temporary_path = None
            prepared.append(clip_path)
        except Exception as exc:  # reported via on_fallback
            debug(
                "model",
                f"sample clip fallback to full file={os.path.basename(path)!r} "
                f"error={type(exc).__name__}: {exc}",
            )
            if on_fallback is not None:
                on_fallback(path, exc)
            prepared.append(path)
        finally:
            if temporary_path is not None:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass
    # After preparing, so clips this run reuses have been marked as used.
    cleanup_stale_sample_clips()
    return prepared
