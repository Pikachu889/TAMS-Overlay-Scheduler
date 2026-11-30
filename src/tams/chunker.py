"""Payload generation and segmentation for the TAMS overlay testbed."""

from __future__ import annotations

import asyncio
import os
import random
from collections.abc import Sequence

Chunk = tuple[int, bytes]


def generate_payload(
    size_bytes: int,
    *,
    deterministic: bool = True,
    seed: int = 42,
) -> bytes:
    """Generate an in-memory binary payload of ``size_bytes`` bytes.

    Args:
        size_bytes: Total payload size in bytes. Must be non-negative.
        deterministic: If True, generate reproducible pseudo-random bytes using
            ``seed`` (recommended for early development and regression checks).
            If False, use ``os.urandom`` for cryptographic random bytes.
        seed: Seed used when ``deterministic`` is True.

    Returns:
        Raw payload bytes of exact length ``size_bytes``.
    """
    if size_bytes < 0:
        raise ValueError(f"size_bytes must be non-negative, got {size_bytes}")
    if size_bytes == 0:
        return b""
    if deterministic:
        return random.Random(seed).randbytes(size_bytes)
    return os.urandom(size_bytes)


def segment_payload(payload: bytes, chunk_size: int) -> list[Chunk]:
    """Split ``payload`` into ``(chunk_id, payload_bytes)`` pairs.

    Preserves the final chunk even when its length is smaller than ``chunk_size``.
    """
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")
    if not payload:
        return []

    return [
        (chunk_id, payload[offset : offset + chunk_size])
        for chunk_id, offset in enumerate(range(0, len(payload), chunk_size))
    ]


def build_chunk_queue(chunks: Sequence[Chunk]) -> asyncio.Queue[Chunk]:
    """Load ``(chunk_id, payload_bytes)`` pairs into an ``asyncio.Queue``."""
    queue: asyncio.Queue[Chunk] = asyncio.Queue()
    for chunk in chunks:
        queue.put_nowait(chunk)
    return queue


def create_chunk_queue(
    total_bytes: int,
    chunk_size: int,
    *,
    deterministic: bool = True,
    seed: int = 42,
) -> asyncio.Queue[Chunk]:
    """Generate a payload, segment it into chunks, and return a populated queue."""
    payload = generate_payload(total_bytes, deterministic=deterministic, seed=seed)
    chunks = segment_payload(payload, chunk_size)
    return build_chunk_queue(chunks)


def verify_chunks(payload: bytes, chunks: Sequence[Chunk]) -> None:
    """Verify chunk ID uniqueness, total length, and lossless reconstruction."""
    chunk_ids = [chunk_id for chunk_id, _ in chunks]
    if len(chunk_ids) != len(set(chunk_ids)):
        raise ValueError("Duplicate chunk_id detected")

    total_chunk_bytes = sum(len(data) for _, data in chunks)
    if total_chunk_bytes != len(payload):
        raise ValueError(
            f"Chunk length sum ({total_chunk_bytes}) != payload length ({len(payload)})"
        )

    reconstructed = b"".join(data for _, data in sorted(chunks, key=lambda item: item[0]))
    if reconstructed != payload:
        raise ValueError("Reconstructed bytes do not match original payload")


def _run_local_verification() -> None:
    """Run local self-checks with small deterministic payloads."""
    test_cases = [
        # (payload_bytes, chunk_size_bytes)
        (1_300_000, 512 * 1024),  # Non-divisible: 2 full 512 KB chunks + 1 partial tail
        (1_024 * 1024, 512 * 1024),  # Exact multiple: 2 full 512 KB chunks
        (0, 512 * 1024),  # Empty payload edge case
    ]

    for total_bytes, chunk_size in test_cases:
        payload = generate_payload(total_bytes, deterministic=True, seed=42)
        chunks = segment_payload(payload, chunk_size)
        verify_chunks(payload, chunks)

        queue = build_chunk_queue(chunks)
        assert queue.qsize() == len(chunks)

        sizes = [len(data) for _, data in chunks]
        print(
            f"[PASS] payload={total_bytes} B, chunk_size={chunk_size} B -> "
            f"{len(chunks)} chunks (sizes={sizes})"
        )


if __name__ == "__main__":
    _run_local_verification()
