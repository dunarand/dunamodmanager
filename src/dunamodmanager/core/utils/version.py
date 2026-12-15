"""Version parsing and comparison utilities."""

import re

_TAG_WEIGHTS: dict[str, int] = {
    "dev": -50,
    "alpha": -40,
    "a": -40,
    "beta": -30,
    "b": -30,
    "rc": -20,
    "preview": -10,
    "pre": -10,
    "patch": 10,
    "p": 10,
    "post": 10,
}


def parse_version(v_str: str | None) -> tuple:
    """
    Parse a version string into a comparable version tuple:
    (numeric_tuple, pre_release_weight, patch_letter_val)
    """
    if not v_str:
        return ()

    s = str(v_str).strip()
    s = re.sub(r"^[vV]", "", s)
    # Split leading zeroes in subcomponents (e.g. .05 -> .0.5, .01 -> .0.1)
    s = re.sub(r"\.0+([1-9]\d*)", r".0.\1", s)
    s = re.sub(r"[\.xX]+$", ".0", s)

    # Extract pre-release keyword if any
    pre_val = 0.0
    pre_match = re.search(
        r"[-_\s](alpha|beta|rc|dev|preview|pre)[\.\-_]?(\d*)",
        s,
        re.IGNORECASE,
    )
    if pre_match:
        tag = pre_match.group(1).lower()
        sub = int(pre_match.group(2)) if pre_match.group(2) else 0
        pre_val = _TAG_WEIGHTS.get(tag, -1) + (sub / 100.0)
        s = s[: pre_match.start()] + s[pre_match.end() :]

    # Extract digits and single patch letters
    raw_nums: list[int] = []
    patch_letter = 0
    for chunk in re.split(r"[\.\s_\-]+", s):
        if not chunk:
            continue
        parts = re.findall(r"\d+|[a-zA-Z]+", chunk)
        for p in parts:
            if p.isdigit():
                raw_nums.append(int(p))
            elif len(p) == 1 and p.isalpha():
                patch_letter = ord(p.lower()) - ord("a") + 1

    while len(raw_nums) > 1 and raw_nums[-1] == 0:
        raw_nums.pop()

    return (tuple(raw_nums), pre_val, patch_letter)


def is_version_newer(
    candidate: str | None,
    current: str | None,
    allow_missing_current: bool = True,
) -> bool:
    """
    Returns True if candidate version is strictly newer than current version.
    Returns False if candidate is invalid, older, or equal.
    If candidate is present and current is None or empty, returns True if
    allow_missing_current is True.
    """
    if not candidate:
        return False
    if not current:
        return allow_missing_current

    cand_p = parse_version(candidate)
    curr_p = parse_version(current)
    if not cand_p or not curr_p:
        return candidate.strip() != current.strip()

    cand_nums, cand_pre, cand_patch = cand_p
    curr_nums, curr_pre, curr_patch = curr_p

    max_l = max(len(cand_nums), len(curr_nums))
    c_padded = cand_nums + (0,) * (max_l - len(cand_nums))
    u_padded = curr_nums + (0,) * (max_l - len(curr_nums))

    if c_padded != u_padded:
        return c_padded > u_padded

    if cand_pre != curr_pre:
        return cand_pre > curr_pre

    return cand_patch > curr_patch
