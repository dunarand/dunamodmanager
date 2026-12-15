"""Order-preserving longest common subsequence matching for incremental list updates."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Hashable, Sequence


def lcs_match_keys(
    old_keys: Sequence[Hashable], new_keys: Sequence[Hashable]
) -> list[tuple[int, int]]:
    """Return maximally long, order-preserving (old_idx, new_idx) pairs for identical keys."""
    if not old_keys or not new_keys:
        return []
    positions_by_key: dict[Hashable, list[int]] = {}
    for old_idx in range(len(old_keys) - 1, -1, -1):
        positions_by_key.setdefault(old_keys[old_idx], []).append(old_idx)

    tails: list[int] = []
    tail_nodes: list[tuple[int, int, int]] = []
    prev_by_len: list[int] = []

    for new_idx, key in enumerate(new_keys):
        occ = positions_by_key.get(key)
        if not occ:
            continue
        for old_idx in occ:
            pos = bisect_left(tails, old_idx)
            prev_node = prev_by_len[pos - 1] if pos > 0 else -1
            node_idx = len(tail_nodes)
            tail_nodes.append((old_idx, new_idx, prev_node))
            if pos == len(tails):
                tails.append(old_idx)
                prev_by_len.append(node_idx)
            else:
                tails[pos] = old_idx
                prev_by_len[pos] = node_idx

    if not prev_by_len:
        return []
    matches: list[tuple[int, int]] = []
    cursor = prev_by_len[-1]
    while cursor != -1:
        old_idx, new_idx, prev_node = tail_nodes[cursor]
        matches.append((old_idx, new_idx))
        cursor = prev_node
    matches.reverse()
    return matches
