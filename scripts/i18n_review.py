"""Translator review workflows: pending queues, interactive CLI review, and GitHub confirmations."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__:
    from . import i18n_freshness as freshness
    from . import terminology
else:
    import i18n_freshness as freshness
    import terminology

AUTHORIZED_ACTOR_ROLES: frozenset[str] = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR", "ADMIN", "MAINTAIN", "WRITE"}
)

_PREVIEW_HEADER_RE = re.compile(
    r"<!--\s*dmm-i18n-review:\s*locale=([A-Za-z0-9][A-Za-z0-9_-]*)\s*-->"
)
_CONFIRM_LINE_RE = re.compile(
    r"^\s*-\s*\[(?P<checked>[ xX])\]\s+.*?<!--\s*dmm-confirm:\s*"
    r"owner=(?P<owner>[^\s]+)\s+"
    r"key=(?P<key>[^\s]+)\s+"
    r"source=(?P<source>sha256:[0-9a-f]{64})\s+"
    r"translation=(?P<translation>sha256:[0-9a-f]{64})\s*-->\s*$"
)


def normalize_component(component: str | None) -> str | None:
    """Normalize component filter aliases."""
    if component is None:
        return None
    mapping = {
        "app": "app",
        "application": "app",
        "legacy": "legacy",
        "generic": "generic",
        "workflow": "workflow",
        "game": "game",
        "plugin": "game",
        "help": "help",
    }
    normalized = mapping.get(component.strip().lower())
    if normalized is None:
        raise ValueError(f"Unsupported component filter: {component!r}")
    return normalized


def matches_owner_scope(
    owner: str,
    *,
    component: str | None = None,
    owner_filter: str | None = None,
    plugin: str | None = None,
    workflow: str | None = None,
) -> bool:
    """Return True when an owner matches the requested component/owner/plugin/workflow filters."""
    if owner_filter is not None and owner != owner_filter:
        return False
    if plugin is not None and owner != f"plugin:{plugin}":
        return False
    if workflow is not None and owner != f"workflow:{workflow}":
        return False
    norm_component = normalize_component(component)
    if norm_component is None:
        return True
    if norm_component == "app":
        return owner == "app"
    if norm_component == "legacy":
        return owner == "legacy"
    if norm_component == "generic":
        return owner == "generic"
    if norm_component == "workflow":
        return owner.startswith("workflow:")
    if norm_component == "game":
        return owner.startswith("plugin:")
    if norm_component == "help":
        return owner == "help"
    return False


def load_terminology_registry(docs_dir: Path) -> dict[str, dict[str, Any]]:
    """Load canonical terminology registry when present, returning empty mapping if absent."""
    registry_path = docs_dir / "terminology.yaml"
    if not registry_path.is_file():
        return {}
    return terminology.load_registry(docs_dir)


def load_locale_terminology(
    docs_dir: Path,
    locale: str,
    registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> terminology.LocaleTerminology | None:
    """Load optional validated locale companion terminology, returning None if absent."""
    resolved_registry = registry if registry is not None else load_terminology_registry(docs_dir)
    if not resolved_registry:
        return None
    return terminology.load_locale_companion(docs_dir, locale, resolved_registry)


def _message_text(value: freshness.MessageValue) -> str:
    if isinstance(value, str):
        return value
    return " ".join(value.values())


def find_relevant_terms(
    english_value: freshness.MessageValue,
    registry: Mapping[str, Mapping[str, Any]],
    *,
    locale_terminology: terminology.LocaleTerminology | None = None,
) -> tuple[dict[str, Any], ...]:
    """Find terminology registry concepts referenced in an English message.

    Matches English concepts only; sentence translation stays independent of term lookup.
    """
    if not registry:
        return ()
    haystack = _message_text(english_value).casefold()
    matches: list[dict[str, Any]] = []
    for concept_id in sorted(registry):
        entry = registry[concept_id]
        candidates = [entry["term"], *entry.get("avoid", ())]
        matched = False
        for phrase in candidates:
            tokens = phrase.casefold().split()
            if not tokens:
                continue
            pattern = r"\b" + r"\s+".join(re.escape(tok) for tok in tokens) + r"s?\b"
            if re.search(pattern, haystack):
                matched = True
                break
        if matched:
            resolved = terminology.resolve_locale_term(concept_id, entry, locale_terminology)
            matches.append(
                {
                    "id": concept_id,
                    "term": resolved.english_term,
                    "english_term": resolved.english_term,
                    "preferred_term": resolved.preferred_term,
                    "definition": resolved.definition,
                    "guidance": resolved.guidance,
                    "english_guidance": resolved.english_guidance,
                    "locale_guidance": resolved.locale_guidance,
                    "status": resolved.status,
                    "fallback": resolved.fallback,
                    "stale": resolved.stale,
                    "stale_reason": resolved.stale_reason,
                }
            )
    return tuple(matches)


@dataclass(frozen=True)
class PendingItem:
    """A single missing or outdated translation entry with full review context."""

    owner: str
    key: str
    state: freshness.FreshnessState
    reason: str | None
    english_file: str
    locale_file: str
    english: freshness.MessageValue
    reviewed_english: freshness.MessageValue | None
    translation: freshness.MessageValue | None
    source_fingerprint: str
    translation_fingerprint: str | None
    usage: tuple[dict[str, Any], ...]
    terms: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "key": self.key,
            "state": str(self.state),
            "reason": self.reason,
            "english_file": self.english_file,
            "locale_file": self.locale_file,
            "english": self.english,
            "reviewed_english": self.reviewed_english,
            "translation": self.translation,
            "source_fingerprint": self.source_fingerprint,
            "translation_fingerprint": self.translation_fingerprint,
            "usage": list(self.usage),
            "terms": list(self.terms),
        }


@dataclass(frozen=True)
class ReviewConfirmation:
    """Parsed version-bound acceptance confirmation from a review checklist."""

    owner: str
    key: str
    source_fingerprint: str
    translation_fingerprint: str
    checked: bool


@dataclass(frozen=True)
class ConfirmationResult:
    """Outcome of processing a single version-bound confirmation."""

    owner: str
    key: str
    accepted: bool
    status: str
    detail: str


@dataclass(frozen=True)
class InteractiveReviewSummary:
    """Summary of an interactive CLI review session."""

    edited: int
    accepted: int
    skipped: int
    remaining: int
    quit_early: bool


def format_message_value(value: freshness.MessageValue) -> str:
    """Render a string or plural message compactly for terminal or markdown display."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _format_term_summary(term: Mapping[str, Any], *, style: str) -> str:
    english_term = str(term.get("english_term") or term["term"])
    preferred_term = str(term.get("preferred_term") or english_term)
    guidance = str(term["guidance"])
    is_fallback = bool(
        term.get("fallback", preferred_term == english_term and not term.get("locale_guidance"))
    )
    is_stale = bool(term.get("stale", False))

    if style == "report":
        if is_fallback:
            return f"{english_term} [English fallback] ({guidance})"
        stale_tag = " [stale guidance]" if is_stale else ""
        return f"{english_term} -> {preferred_term}{stale_tag} ({guidance})"

    if style == "preview":
        if is_fallback:
            return f"**{english_term}** [English fallback]: {guidance}"
        stale_tag = " [stale guidance]" if is_stale else ""
        return f"**{english_term}** -> **{preferred_term}**{stale_tag}: {guidance}"

    if is_fallback:
        return f"Term [{english_term}]: {guidance} [English fallback]"
    stale_tag = " [stale guidance]" if is_stale else ""
    return f"Term [{english_term} -> {preferred_term}]{stale_tag}: {guidance}"


def render_pending_report(locale: str, items: Sequence[PendingItem]) -> str:
    """Format pending missing/outdated items grouped by owner for terminal display."""
    if not items:
        return f"No pending translations for {locale}."

    grouped: dict[str, list[PendingItem]] = {}
    for item in items:
        grouped.setdefault(item.owner, []).append(item)

    missing_count = sum(1 for item in items if item.state is freshness.FreshnessState.MISSING)
    outdated_count = sum(1 for item in items if item.state is freshness.FreshnessState.OUTDATED)
    lines = [
        f"Pending translations for {locale}: {len(items)} item(s) "
        f"({missing_count} missing, {outdated_count} outdated)"
    ]
    for owner, owner_items in grouped.items():
        lines.append(f"\n[{owner}] ({len(owner_items)} pending) — {owner_items[0].locale_file}")
        for item in owner_items:
            tag = (
                f"{item.state.value}: {item.reason}"
                if item.state is freshness.FreshnessState.OUTDATED and item.reason
                else item.state.value
            )
            lines.append(f"  - {item.key} [{tag}]")
            if item.reviewed_english is not None:
                lines.append(
                    f"      Previous English: {format_message_value(item.reviewed_english)}"
                )
            lines.append(f"      Current English:  {format_message_value(item.english)}")
            if item.translation is not None:
                lines.append(f"      Translation:      {format_message_value(item.translation)}")
            if item.usage:
                locs = ", ".join(
                    f"{u['file']}:{u['line']} ({u['context']})" for u in item.usage[:3]
                )
                extra = f" (+{len(item.usage) - 3} more)" if len(item.usage) > 3 else ""
                lines.append(f"      Usage:            {locs}{extra}")
            if item.terms:
                term_notes = "; ".join(_format_term_summary(t, style="report") for t in item.terms)
                lines.append(f"      Terminology:      {term_notes}")
    return "\n".join(lines)


def render_review_preview(locale: str, items: Sequence[PendingItem]) -> str:
    """Render a human-readable, version-bound Markdown review checklist for PRs and GitHub."""
    safe_locale = freshness.validate_locale_code(locale)
    confirmable = [
        item
        for item in items
        if item.state is freshness.FreshnessState.OUTDATED
        and item.translation is not None
        and item.translation_fingerprint is not None
    ]
    lines = [
        f"<!-- dmm-i18n-review: locale={safe_locale} -->",
        f"### Translation Review Preview (`{safe_locale}`)",
        "",
    ]
    if not confirmable:
        lines.append("No outdated translations with existing wording are pending confirmation.")
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "Check each entry whose existing translation you confirm is accurate for the current English text.",
            "Unchecked entries remain pending. Confirmations are bound to the displayed versions.",
            "",
        ]
    )
    for item in confirmable:
        token = (
            f"<!-- dmm-confirm: owner={item.owner} key={item.key} "
            f"source={item.source_fingerprint} "
            f"translation={item.translation_fingerprint} -->"
        )
        lines.append(f"- [ ] `{item.owner}::{item.key}` (`{item.locale_file}`) {token}")
        if item.reviewed_english is not None:
            lines.append(f"  - Previous English: `{format_message_value(item.reviewed_english)}`")
        lines.append(f"  - Current English: `{format_message_value(item.english)}`")
        if item.translation is not None:
            lines.append(f"  - Existing translation: `{format_message_value(item.translation)}`")
        if item.usage:
            locs = ", ".join(f"`{u['file']}:{u['line']}`" for u in item.usage[:3])
            lines.append(f"  - Usage: {locs}")
        if item.terms:
            terms_str = "; ".join(_format_term_summary(t, style="preview") for t in item.terms)
            lines.append(f"  - Terminology: {terms_str}")
    return "\n".join(lines) + "\n"


def parse_review_confirmations(markdown_text: str) -> tuple[str | None, list[ReviewConfirmation]]:
    """Parse version-bound review confirmations from a Markdown preview/comment."""
    header_match = _PREVIEW_HEADER_RE.search(markdown_text)
    locale = header_match.group(1) if header_match else None
    confirmations: list[ReviewConfirmation] = []
    for line in markdown_text.splitlines():
        match = _CONFIRM_LINE_RE.match(line)
        if not match:
            continue
        confirmations.append(
            ReviewConfirmation(
                owner=match.group("owner"),
                key=match.group("key"),
                source_fingerprint=match.group("source"),
                translation_fingerprint=match.group("translation"),
                checked=match.group("checked").lower() == "x",
            )
        )
    return locale, confirmations


def is_authorized_reviewer(
    actor_role: str | None,
    *,
    authorized_roles: frozenset[str] = AUTHORIZED_ACTOR_ROLES,
) -> bool:
    """Verify whether an actor role has authority to confirm translation reviews."""
    if not actor_role or not isinstance(actor_role, str):
        return False
    return actor_role.strip().upper() in {role.upper() for role in authorized_roles}


def apply_review_confirmations(
    *,
    locale: str,
    confirmations: Sequence[ReviewConfirmation],
    actor_role: str | None,
    owner_english: Mapping[str, Mapping[str, Any]],
    owner_locale: Mapping[str, Mapping[str, Any]],
    owner_records: Mapping[str, Mapping[str, freshness.ReviewRecord]],
    validate_translation: Callable[[str, str, Any, Any], str | None] | None = None,
    authorized_roles: frozenset[str] = AUTHORIZED_ACTOR_ROLES,
) -> tuple[dict[str, dict[str, freshness.ReviewRecord]], list[ConfirmationResult]]:
    """Apply authorized version-bound confirmations without editing locale catalog files.

    Rejects unauthorized actors and confirmations whose English or translation version has
    been superseded. Leaves unchecked/skipped entries pending.
    """
    freshness.validate_locale_code(locale)
    updated_by_owner: dict[str, dict[str, freshness.ReviewRecord]] = {
        owner: dict(records) for owner, records in owner_records.items()
    }
    checked = [conf for conf in confirmations if conf.checked]
    if not checked:
        return updated_by_owner, []

    if not is_authorized_reviewer(actor_role, authorized_roles=authorized_roles):
        return updated_by_owner, [
            ConfirmationResult(
                owner=conf.owner,
                key=conf.key,
                accepted=False,
                status="unauthorized",
                detail=f"Actor role {actor_role!r} is not authorized to confirm translations",
            )
            for conf in checked
        ]

    results: list[ConfirmationResult] = []
    approvals_by_owner: dict[str, list[freshness.ReviewApproval]] = {}

    for conf in checked:
        english_map = owner_english.get(conf.owner)
        locale_map = owner_locale.get(conf.owner)
        if english_map is None or conf.key not in english_map:
            results.append(
                ConfirmationResult(
                    owner=conf.owner,
                    key=conf.key,
                    accepted=False,
                    status="english_missing",
                    detail="English key no longer exists",
                )
            )
            continue
        if locale_map is None or conf.key not in locale_map:
            results.append(
                ConfirmationResult(
                    owner=conf.owner,
                    key=conf.key,
                    accepted=False,
                    status="translation_missing",
                    detail="Translation is absent; cannot accept unchanged wording",
                )
            )
            continue

        current_en = english_map[conf.key]
        current_tr = locale_map[conf.key]
        try:
            current_src_fp = freshness.message_fingerprint(current_en)
            current_tr_fp = freshness.message_fingerprint(current_tr)
        except ValueError as exc:
            results.append(
                ConfirmationResult(
                    owner=conf.owner,
                    key=conf.key,
                    accepted=False,
                    status="invalid",
                    detail=str(exc),
                )
            )
            continue

        if conf.source_fingerprint != current_src_fp:
            results.append(
                ConfirmationResult(
                    owner=conf.owner,
                    key=conf.key,
                    accepted=False,
                    status="superseded_english",
                    detail="English changed since preview; confirmation rejected",
                )
            )
            continue

        if conf.translation_fingerprint != current_tr_fp:
            results.append(
                ConfirmationResult(
                    owner=conf.owner,
                    key=conf.key,
                    accepted=False,
                    status="superseded_translation",
                    detail="Translation changed since preview; confirmation rejected",
                )
            )
            continue

        if validate_translation is not None:
            problem = validate_translation(conf.owner, conf.key, current_en, current_tr)
            if problem is not None:
                results.append(
                    ConfirmationResult(
                        owner=conf.owner,
                        key=conf.key,
                        accepted=False,
                        status="contract_error",
                        detail=problem,
                    )
                )
                continue

        approvals_by_owner.setdefault(conf.owner, []).append(
            freshness.ReviewApproval.from_messages(conf.owner, conf.key, current_en, current_tr)
        )

    for owner, approvals in approvals_by_owner.items():
        reconciled, outcomes = freshness.reconcile_approvals(
            owner,
            english_entries=owner_english.get(owner, {}),
            locale_entries=owner_locale.get(owner, {}),
            existing_records=updated_by_owner.get(owner, {}),
            approvals=approvals,
        )
        updated_by_owner[owner] = reconciled
        for outcome in outcomes:
            results.append(
                ConfirmationResult(
                    owner=outcome.owner,
                    key=outcome.key,
                    accepted=outcome.status is freshness.ApprovalStatus.ACCEPTED,
                    status=outcome.status.value,
                    detail=outcome.detail,
                )
            )

    return updated_by_owner, results


def run_interactive_review(
    items: Sequence[PendingItem],
    *,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
    on_edit: Callable[[PendingItem, freshness.MessageValue], str | None],
    on_accept: Callable[[PendingItem], str | None],
) -> InteractiveReviewSummary:
    """Drive an interactive edit / accept / skip / quit review session over pending items."""
    edited = 0
    accepted = 0
    skipped = 0
    quit_early = False
    total = len(items)

    for index, item in enumerate(items, start=1):
        output_fn(f"\n[{index}/{total}] {item.owner} :: {item.key} ({item.state.value})")
        output_fn(f"  File: {item.locale_file}")
        if item.usage:
            locs = ", ".join(f"{u['file']}:{u['line']} ({u['context']})" for u in item.usage[:3])
            output_fn(f"  Usage: {locs}")
        if item.terms:
            for term in item.terms:
                output_fn(f"  {_format_term_summary(term, style='interactive')}")
        if item.reviewed_english is not None:
            output_fn(f"  Previous English: {format_message_value(item.reviewed_english)}")
        output_fn(f"  Current English:  {format_message_value(item.english)}")
        if item.translation is not None:
            output_fn(f"  Existing:         {format_message_value(item.translation)}")

        can_accept = item.translation is not None
        prompt = (
            "Action [e]dit, [a]ccept unchanged, [s]kip, [q]uit: "
            if can_accept
            else "Action [e]dit, [s]kip, [q]uit: "
        )

        while True:
            try:
                choice = input_fn(prompt).strip().lower()
            except EOFError:
                choice = "q"

            if choice in {"q", "quit"}:
                quit_early = True
                break
            if choice in {"s", "skip", ""}:
                skipped += 1
                break
            if choice in {"a", "accept"}:
                if not can_accept:
                    output_fn("  No existing translation to accept; choose edit, skip, or quit.")
                    continue
                err = on_accept(item)
                if err is not None:
                    output_fn(f"  Cannot accept translation: {err}")
                    continue
                accepted += 1
                break
            if choice in {"e", "edit"}:
                new_val = _prompt_new_translation(item, input_fn=input_fn, output_fn=output_fn)
                if new_val is None:
                    continue
                err = on_edit(item, new_val)
                if err is not None:
                    output_fn(f"  Invalid translation: {err}")
                    continue
                edited += 1
                break
            output_fn("  Unknown action. Choose e, a, s, or q.")

        if quit_early:
            break

    processed = edited + accepted + skipped
    remaining = total - processed
    return InteractiveReviewSummary(
        edited=edited,
        accepted=accepted,
        skipped=skipped,
        remaining=remaining,
        quit_early=quit_early,
    )


def _prompt_new_translation(
    item: PendingItem,
    *,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> freshness.MessageValue | None:
    if item.owner == "help":
        try:
            raw = input_fn("  Markdown file (@path) or text: ")
            if raw.startswith("@"):
                raw = Path(raw[1:]).read_text(encoding="utf-8")
            return raw if raw.strip() else None
        except (EOFError, OSError, ValueError) as exc:
            output_fn(f"  Cannot read Markdown: {exc}")
            return None
    if isinstance(item.english, dict):
        output_fn('  Enter plural forms as JSON object (e.g. {"one": "...", "other": "..."}):')
        try:
            raw = input_fn("  Translation JSON: ").strip()
        except EOFError:
            output_fn("  Input cancelled.")
            return None
        if not raw:
            output_fn("  Empty input cancelled.")
            return None
        try:
            parsed = json.loads(raw)
            return freshness.canonical_message(parsed)
        except (json.JSONDecodeError, ValueError) as exc:
            output_fn(f"  Invalid plural JSON: {exc}")
            return None

    try:
        raw = input_fn("  New translation: ")
    except EOFError:
        output_fn("  Input cancelled.")
        return None
    if not raw.strip():
        output_fn("  Empty translation is not allowed.")
        return None
    return raw
