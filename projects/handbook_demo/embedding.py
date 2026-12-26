"""Local handbook preparation and retrieval components."""

from __future__ import annotations

import hashlib
import math
import re


class SeededHashEmbedder:
    """A deterministic local token-hashing embedder used by tests and the demo."""

    def __init__(self, *, seed: str, dimensions: int) -> None:
        self.seed = seed
        self.dimensions = dimensions

    def embed_text(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        tokens = re.findall(r"[\w.]+", text.casefold(), flags=re.UNICODE)
        features = tokens + [
            f"{left}::{right}" for left, right in zip(tokens, tokens[1:])
        ]
        for feature in features:
            digest = hashlib.sha256(f"{self.seed}:{feature}".encode("utf-8")).digest()
            index = int.from_bytes(digest[:8], "big") % self.dimensions
            vector[index] += 1.0 if digest[8] & 1 else -1.0
        magnitude = math.sqrt(sum(value * value for value in vector))
        if magnitude == 0:
            raise ValueError("text contains no embeddable tokens")
        return [value / magnitude for value in vector]


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise ValueError(
            f"vector dimensions differ: query has {len(left)}, stored vector has {len(right)}"
        )
    return sum(left_value * right_value for left_value, right_value in zip(left, right))
