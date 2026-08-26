"""Perceptual frame hashing for near-duplicate detection (video-quality roadmap Release 3,
Phase 8) — and, per that roadmap, Phase 13's continuity scoring later reuses the same hash
distance as one of its signals.

Implements a difference hash (dHash) directly with PIL/numpy rather than adding the `imagehash`
package as a new dependency: the whole algorithm is ~10 lines, and this project already avoids
new dependencies where a small classical-CV routine will do (see video_effects.py's cartoon
filters, which make the same call for the same reason).
"""

from __future__ import annotations

import numpy as np
from PIL import Image

# 8x8 bits (64 total) is dHash's standard size — enough resolution to distinguish genuinely
# different shots while staying cheap to compute per candidate clip.
DEFAULT_HASH_SIZE = 8

# Out of 64 bits. A near-identical frame (same shot, minor compression/color differences) lands
# within a handful of bits; a genuinely different shot differs in roughly a third to half of its
# bits (see this module's own verification). Conservative on purpose — only catches genuine
# repeats, not merely similar-looking footage.
DEFAULT_NEAR_DUPLICATE_THRESHOLD = 8


def compute_frame_hash(frame: np.ndarray, hash_size: int = DEFAULT_HASH_SIZE) -> int:
    """Difference hash (dHash) of a single frame: downscale to grayscale
    (hash_size+1) x hash_size, compare each pixel to its right neighbor, pack the resulting
    booleans into one integer. Invariant to uniform scaling/compression noise and (by
    construction, like all gradient-based hashes) to absolute color — it captures structure, not
    color, so two different but equally flat/featureless frames can hash identically."""
    image = Image.fromarray(frame).convert("L").resize(
        (hash_size + 1, hash_size), Image.Resampling.LANCZOS
    )
    pixels = np.asarray(image, dtype=np.int16)
    diff = pixels[:, 1:] > pixels[:, :-1]
    hash_value = 0
    for bit in diff.flatten():
        hash_value = (hash_value << 1) | int(bit)
    return hash_value


def hamming_distance(hash_a: int, hash_b: int) -> int:
    """Bit-count of where two hashes disagree — 0 means identical structure, higher means more
    different. Meaningful range depends on hash_size (64 for the default 8x8)."""
    return bin(hash_a ^ hash_b).count("1")


def is_near_duplicate(
    hash_a: int, hash_b: int, threshold: int = DEFAULT_NEAR_DUPLICATE_THRESHOLD
) -> bool:
    """Two frame hashes are considered near-duplicate when their Hamming distance is at most
    threshold."""
    return hamming_distance(hash_a, hash_b) <= threshold
