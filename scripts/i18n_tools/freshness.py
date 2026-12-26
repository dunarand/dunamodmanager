"""Translation freshness tracking, canonical message fingerprinting, and review metadata."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

MessageValue = str | dict[str, str]

METADATA_DIR_NAME = ".metadata"
METADATA_SCHEMA_VERSION = 1
EVIDENCE_SCHEMA_VERSION = 1

_LOCALE_CODE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class FreshnessState(StrEnum):
    """Classification of a locale entry relative to English and review metadata."""

    CURRENT = "current"
    MISSING = "missing"
    OUTDATED = "outdated"
    OBSOLETE = "obsolete"


class ApprovalStatus(StrEnum):
    """Outcome of reconciling a single review approval against current catalogs."""

    ACCEPTED = "accepted"
    ENGLISH_CHANGED = "english_changed"
    TRANSLATION_CHANGED = "translation_changed"
    TRANSLATION_MISSING = "translation_missing"
    ENGLISH_MISSING = "english_missing"
    STALE_SUPERSEDED = "stale_superseded"
    AMBIGUOUS = "ambiguous"
    INVALID = "invalid"


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"Duplicate JSON property '{key}'")
        data[key] = value
    return data


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, delete=False, encoding="utf-8"
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def validate_locale_code(locale: str) -> str:
    """Validate that a locale identifier is a safe single path segment."""
    if not isinstance(locale, str) or not _LOCALE_CODE_RE.fullmatch(locale):
        raise ValueError(f"Invalid locale code: {locale!r}")
    return locale


def is_valid_fingerprint(value: Any) -> bool:
    return isinstance(value, str) and bool(_FINGERPRINT_RE.fullmatch(value))


def canonical_message(value: Any) -> MessageValue:
    """Return a deterministic canonical representation of a string or plural message."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if not value or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            raise ValueError(
                "Plural message must be a non-empty mapping of string categories to strings"
            )
        return {k: value[k] for k in sorted(value)}
    raise ValueError("Message value must be a string or plural mapping")


def message_fingerprint(value: Any) -> str:
    """Hash canonical message content, ignoring JSON formatting and key order."""
    canonical = canonical_message(value)
    serialized = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def metadata_path(master_path: Path, locale: str) -> Path:
    """Return the review metadata file path beside an owner's English catalog."""
    safe_locale = validate_locale_code(locale)
    meta_dir = master_path.parent / METADATA_DIR_NAME
    target = meta_dir / f"{safe_locale}.json"
    if (
        meta_dir.is_symlink()
        or target.is_symlink()
        or not target.resolve().is_relative_to(meta_dir.resolve())
    ):
        raise ValueError(f"Metadata path escapes metadata directory: {target}")
    return target


@dataclass(frozen=True)
class ReviewRecord:
    """Machine-owned review state for a single (locale, owner, key) message."""

    reviewed_english: MessageValue
    source_fingerprint: str
    translation_fingerprint: str

    @classmethod
    def from_messages(
        cls, reviewed_english: MessageValue, reviewed_translation: MessageValue
    ) -> ReviewRecord:
        canonical_en = canonical_message(reviewed_english)
        return cls(
            reviewed_english=canonical_en,
            source_fingerprint=message_fingerprint(canonical_en),
            translation_fingerprint=message_fingerprint(reviewed_translation),
        )

    def is_consistent(self) -> bool:
        try:
            expected_source = message_fingerprint(self.reviewed_english)
        except ValueError:
            return False
        return (
            is_valid_fingerprint(self.source_fingerprint)
            and is_valid_fingerprint(self.translation_fingerprint)
            and self.source_fingerprint == expected_source
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reviewed_english": canonical_message(self.reviewed_english),
            "source_fingerprint": self.source_fingerprint,
            "translation_fingerprint": self.translation_fingerprint,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ReviewRecord:
        if not isinstance(data, dict):
            raise ValueError("Review record must be a JSON object")
        allowed = {"reviewed_english", "source_fingerprint", "translation_fingerprint"}
        extra = set(data) - allowed
        if extra:
            raise ValueError(f"Unexpected review record field(s): {sorted(extra)}")
        for required in allowed:
            if required not in data:
                raise ValueError(f"Review record missing required field '{required}'")
        reviewed_english = canonical_message(data["reviewed_english"])
        source_fp = data["source_fingerprint"]
        translation_fp = data["translation_fingerprint"]
        if not is_valid_fingerprint(source_fp):
            raise ValueError(f"Invalid source_fingerprint: {source_fp!r}")
        if not is_valid_fingerprint(translation_fp):
            raise ValueError(f"Invalid translation_fingerprint: {translation_fp!r}")
        record = cls(
            reviewed_english=reviewed_english,
            source_fingerprint=source_fp,
            translation_fingerprint=translation_fp,
        )
        if not record.is_consistent():
            raise ValueError("source_fingerprint does not match reviewed_english snapshot")
        return record


@dataclass(frozen=True)
class ReviewApproval:
    """Persisted review evidence bound to exact English and translation versions."""

    owner: str
    key: str
    reviewed_english: MessageValue
    source_fingerprint: str
    translation_fingerprint: str

    @classmethod
    def from_messages(
        cls,
        owner: str,
        key: str,
        reviewed_english: MessageValue,
        reviewed_translation: MessageValue,
    ) -> ReviewApproval:
        canonical_en = canonical_message(reviewed_english)
        return cls(
            owner=owner,
            key=key,
            reviewed_english=canonical_en,
            source_fingerprint=message_fingerprint(canonical_en),
            translation_fingerprint=message_fingerprint(reviewed_translation),
        )

    def is_consistent(self) -> bool:
        if not self.owner or not self.key:
            return False
        try:
            expected_source = message_fingerprint(self.reviewed_english)
        except ValueError:
            return False
        return (
            is_valid_fingerprint(self.source_fingerprint)
            and is_valid_fingerprint(self.translation_fingerprint)
            and self.source_fingerprint == expected_source
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "key": self.key,
            "reviewed_english": canonical_message(self.reviewed_english),
            "source_fingerprint": self.source_fingerprint,
            "translation_fingerprint": self.translation_fingerprint,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ReviewApproval:
        if not isinstance(data, dict):
            raise ValueError("Review approval must be a JSON object")
        required = {
            "owner",
            "key",
            "reviewed_english",
            "source_fingerprint",
            "translation_fingerprint",
        }
        missing = required - set(data)
        if missing:
            raise ValueError(f"Review approval missing required field(s): {sorted(missing)}")
        extra = set(data) - required
        if extra:
            raise ValueError(f"Unexpected review approval field(s): {sorted(extra)}")
        owner = data["owner"]
        key = data["key"]
        if not isinstance(owner, str) or not owner:
            raise ValueError("Review approval owner must be a non-empty string")
        if not isinstance(key, str) or not key:
            raise ValueError("Review approval key must be a non-empty string")
        reviewed_english = canonical_message(data["reviewed_english"])
        source_fp = data["source_fingerprint"]
        translation_fp = data["translation_fingerprint"]
        if not is_valid_fingerprint(source_fp) or not is_valid_fingerprint(translation_fp):
            raise ValueError("Review approval contains an invalid fingerprint")
        approval = cls(
            owner=owner,
            key=key,
            reviewed_english=reviewed_english,
            source_fingerprint=source_fp,
            translation_fingerprint=translation_fp,
        )
        if not approval.is_consistent():
            raise ValueError("Review approval source_fingerprint does not match reviewed_english")
        return approval


@dataclass(frozen=True)
class ApprovalOutcome:
    """Result of applying a review approval during reconciliation."""

    owner: str
    key: str
    status: ApprovalStatus
    detail: str


@dataclass(frozen=True)
class EntryFreshness:
    """Freshness classification and context for one (owner, key) entry."""

    owner: str
    key: str
    state: FreshnessState
    english: MessageValue | None = None
    translation: MessageValue | None = None
    reviewed_english: MessageValue | None = None
    source_fingerprint: str | None = None
    translation_fingerprint: str | None = None
    reviewed_source_fingerprint: str | None = None
    reviewed_translation_fingerprint: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "key": self.key,
            "state": str(self.state),
            "reason": self.reason,
            "english": self.english,
            "translation": self.translation,
            "reviewed_english": self.reviewed_english,
            "source_fingerprint": self.source_fingerprint,
            "translation_fingerprint": self.translation_fingerprint,
            "reviewed_source_fingerprint": self.reviewed_source_fingerprint,
            "reviewed_translation_fingerprint": self.reviewed_translation_fingerprint,
        }


@dataclass(frozen=True)
class OwnerFreshnessReport:
    """Separate coverage and freshness totals for a single catalog owner."""

    owner: str
    english_file: Path
    locale_file: Path
    metadata_file: Path
    entries: tuple[EntryFreshness, ...]
    english_total: int
    present: int
    current: int
    outdated: int
    missing: int
    obsolete: int
    metadata_error: str | None = None

    @property
    def coverage(self) -> float | None:
        return (self.present / self.english_total) if self.english_total > 0 else None

    @property
    def freshness(self) -> float | None:
        return (self.current / self.english_total) if self.english_total > 0 else None

    def keys_by_state(self, state: FreshnessState) -> list[str]:
        return [entry.key for entry in self.entries if entry.state is state]

    def to_dict(self, *, include_entries: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "owner": self.owner,
            "english_file": str(self.english_file),
            "locale_file": str(self.locale_file),
            "metadata_file": str(self.metadata_file),
            "english_total": self.english_total,
            "present": self.present,
            "current": self.current,
            "outdated": self.outdated,
            "missing": self.missing,
            "obsolete": self.obsolete,
            "coverage": self.coverage,
            "coverage_display": format_percentage(self.coverage),
            "freshness": self.freshness,
            "freshness_display": format_percentage(self.freshness),
        }
        if self.metadata_error is not None:
            payload["metadata_error"] = self.metadata_error
        if include_entries:
            payload["entries"] = [entry.to_dict() for entry in self.entries]
        return payload


@dataclass(frozen=True)
class LocaleFreshnessReport:
    """Aggregated freshness report across all evaluated owners for one locale."""

    locale: str
    owners: tuple[OwnerFreshnessReport, ...]

    @property
    def english_total(self) -> int:
        return sum(owner.english_total for owner in self.owners)

    @property
    def present(self) -> int:
        return sum(owner.present for owner in self.owners)

    @property
    def current(self) -> int:
        return sum(owner.current for owner in self.owners)

    @property
    def outdated(self) -> int:
        return sum(owner.outdated for owner in self.owners)

    @property
    def missing(self) -> int:
        return sum(owner.missing for owner in self.owners)

    @property
    def obsolete(self) -> int:
        return sum(owner.obsolete for owner in self.owners)

    @property
    def coverage(self) -> float | None:
        total = self.english_total
        return (self.present / total) if total > 0 else None

    @property
    def freshness(self) -> float | None:
        total = self.english_total
        return (self.current / total) if total > 0 else None

    def owner_report(self, owner: str) -> OwnerFreshnessReport | None:
        for report in self.owners:
            if report.owner == owner:
                return report
        return None

    def to_dict(self, *, include_entries: bool = False) -> dict[str, Any]:
        return {
            "locale": self.locale,
            "totals": {
                "english_total": self.english_total,
                "present": self.present,
                "current": self.current,
                "outdated": self.outdated,
                "missing": self.missing,
                "obsolete": self.obsolete,
                "coverage": self.coverage,
                "coverage_display": format_percentage(self.coverage),
                "freshness": self.freshness,
                "freshness_display": format_percentage(self.freshness),
            },
            "owners": [owner.to_dict(include_entries=include_entries) for owner in self.owners],
        }


def format_percentage(ratio: float | None) -> str:
    """Format a coverage or freshness ratio, returning 'N/A' for empty owners."""
    if ratio is None:
        return "N/A"
    return f"{ratio * 100:.1f}%"


def load_review_metadata(
    path: Path,
    *,
    expected_locale: str | None = None,
    expected_owner: str | None = None,
) -> dict[str, ReviewRecord]:
    """Load and validate an owner's review metadata file."""
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f, object_pairs_hook=_unique_json_object)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}:{exc.lineno}:{exc.colno}: error: {exc.msg}") from exc
    except OSError as exc:
        raise ValueError(f"{path}: error: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"{path}: review metadata root must be a JSON object")
    if raw.get("version") != METADATA_SCHEMA_VERSION:
        raise ValueError(f"{path}: unsupported review metadata version {raw.get('version')!r}")
    locale = raw.get("locale")
    if not isinstance(locale, str) or not _LOCALE_CODE_RE.fullmatch(locale):
        raise ValueError(f"{path}: invalid locale field {locale!r}")
    if expected_locale is not None and locale != expected_locale:
        raise ValueError(
            f"{path}: review metadata locale {locale!r} does not match expected {expected_locale!r}"
        )
    owner = raw.get("owner")
    if not isinstance(owner, str) or not owner:
        raise ValueError(f"{path}: invalid owner field {owner!r}")
    if expected_owner is not None and owner != expected_owner:
        raise ValueError(
            f"{path}: review metadata owner {owner!r} does not match expected {expected_owner!r}"
        )
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        raise ValueError(f"{path}: review metadata 'entries' must be a JSON object")

    records: dict[str, ReviewRecord] = {}
    for key, value in entries.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"{path}: invalid review metadata key {key!r}")
        try:
            records[key] = ReviewRecord.from_dict(value)
        except ValueError as exc:
            raise ValueError(f"{path}: invalid review record for '{key}': {exc}") from exc
    return records


def save_review_metadata(
    path: Path,
    *,
    locale: str,
    owner: str,
    records: Mapping[str, ReviewRecord],
) -> None:
    """Persist an owner's review metadata atomically, removing empty metadata files."""
    safe_locale = validate_locale_code(locale)
    if not records:
        if path.exists():
            path.unlink()
        if path.parent.name == METADATA_DIR_NAME and path.parent.is_dir():
            try:
                path.parent.rmdir()
            except OSError:
                pass
        return

    payload = {
        "version": METADATA_SCHEMA_VERSION,
        "locale": safe_locale,
        "owner": owner,
        "entries": {key: records[key].to_dict() for key in sorted(records)},
    }
    _write_json_atomic(path, payload)


def save_review_evidence(
    path: Path,
    *,
    locale: str,
    approvals: Sequence[ReviewApproval],
) -> None:
    """Persist version-bound review approvals atomically for later reconciliation."""
    safe_locale = validate_locale_code(locale)
    payload = {
        "version": EVIDENCE_SCHEMA_VERSION,
        "locale": safe_locale,
        "approvals": [approval.to_dict() for approval in approvals],
    }
    _write_json_atomic(path, payload)


def load_review_evidence(path: Path) -> tuple[str, list[ReviewApproval]]:
    """Load persisted review evidence produced from a contributor baseline or review preview."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f, object_pairs_hook=_unique_json_object)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}:{exc.lineno}:{exc.colno}: error: {exc.msg}") from exc
    except OSError as exc:
        raise ValueError(f"{path}: error: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"{path}: review evidence root must be a JSON object")
    if raw.get("version") != EVIDENCE_SCHEMA_VERSION:
        raise ValueError(f"{path}: unsupported review evidence version {raw.get('version')!r}")
    locale = validate_locale_code(raw.get("locale", ""))
    raw_approvals = raw.get("approvals")
    if not isinstance(raw_approvals, list):
        raise ValueError(f"{path}: review evidence 'approvals' must be a JSON array")
    approvals = [ReviewApproval.from_dict(item) for item in raw_approvals]
    return locale, approvals


def classify_entry(
    owner: str,
    key: str,
    english: Any | None,
    translation: Any | None,
    record: ReviewRecord | None,
    *,
    record_error: str | None = None,
) -> EntryFreshness:
    """Classify one entry as current, missing, outdated, or obsolete."""
    canonical_en: MessageValue | None = None
    src_fp: str | None = None
    if english is not None:
        try:
            canonical_en = canonical_message(english)
            src_fp = message_fingerprint(canonical_en)
        except ValueError:
            canonical_en = None
            src_fp = None

    canonical_tr: MessageValue | None = None
    tr_fp: str | None = None
    if translation is not None:
        try:
            canonical_tr = canonical_message(translation)
            tr_fp = message_fingerprint(canonical_tr)
        except ValueError:
            canonical_tr = None
            tr_fp = None

    reviewed_en = record.reviewed_english if record is not None else None
    reviewed_src_fp = record.source_fingerprint if record is not None else None
    reviewed_tr_fp = record.translation_fingerprint if record is not None else None

    if english is None:
        reason = "english_removed" if translation is not None else "orphaned_review_record"
        return EntryFreshness(
            owner=owner,
            key=key,
            state=FreshnessState.OBSOLETE,
            english=None,
            translation=canonical_tr,
            reviewed_english=reviewed_en,
            source_fingerprint=None,
            translation_fingerprint=tr_fp,
            reviewed_source_fingerprint=reviewed_src_fp,
            reviewed_translation_fingerprint=reviewed_tr_fp,
            reason=reason,
        )

    if translation is None:
        return EntryFreshness(
            owner=owner,
            key=key,
            state=FreshnessState.MISSING,
            english=canonical_en,
            translation=None,
            reviewed_english=reviewed_en,
            source_fingerprint=src_fp,
            translation_fingerprint=None,
            reviewed_source_fingerprint=reviewed_src_fp,
            reviewed_translation_fingerprint=reviewed_tr_fp,
            reason="translation_absent",
        )

    if record_error is not None:
        return EntryFreshness(
            owner=owner,
            key=key,
            state=FreshnessState.OUTDATED,
            english=canonical_en,
            translation=canonical_tr,
            reviewed_english=None,
            source_fingerprint=src_fp,
            translation_fingerprint=tr_fp,
            reviewed_source_fingerprint=None,
            reviewed_translation_fingerprint=None,
            reason="invalid_review_record",
        )

    if record is None:
        return EntryFreshness(
            owner=owner,
            key=key,
            state=FreshnessState.OUTDATED,
            english=canonical_en,
            translation=canonical_tr,
            reviewed_english=None,
            source_fingerprint=src_fp,
            translation_fingerprint=tr_fp,
            reviewed_source_fingerprint=None,
            reviewed_translation_fingerprint=None,
            reason="no_review_record",
        )

    if not record.is_consistent():
        return EntryFreshness(
            owner=owner,
            key=key,
            state=FreshnessState.OUTDATED,
            english=canonical_en,
            translation=canonical_tr,
            reviewed_english=reviewed_en,
            source_fingerprint=src_fp,
            translation_fingerprint=tr_fp,
            reviewed_source_fingerprint=reviewed_src_fp,
            reviewed_translation_fingerprint=reviewed_tr_fp,
            reason="invalid_review_record",
        )

    if src_fp is None or tr_fp is None:
        return EntryFreshness(
            owner=owner,
            key=key,
            state=FreshnessState.OUTDATED,
            english=canonical_en,
            translation=canonical_tr,
            reviewed_english=reviewed_en,
            source_fingerprint=src_fp,
            translation_fingerprint=tr_fp,
            reviewed_source_fingerprint=reviewed_src_fp,
            reviewed_translation_fingerprint=reviewed_tr_fp,
            reason="invalid_message_value",
        )

    source_matches = src_fp == record.source_fingerprint
    translation_matches = tr_fp == record.translation_fingerprint
    if source_matches and translation_matches:
        return EntryFreshness(
            owner=owner,
            key=key,
            state=FreshnessState.CURRENT,
            english=canonical_en,
            translation=canonical_tr,
            reviewed_english=reviewed_en,
            source_fingerprint=src_fp,
            translation_fingerprint=tr_fp,
            reviewed_source_fingerprint=reviewed_src_fp,
            reviewed_translation_fingerprint=reviewed_tr_fp,
            reason=None,
        )

    if not source_matches and not translation_matches:
        reason = "both_changed"
    elif not source_matches:
        reason = "english_changed"
    else:
        reason = "translation_changed"

    return EntryFreshness(
        owner=owner,
        key=key,
        state=FreshnessState.OUTDATED,
        english=canonical_en,
        translation=canonical_tr,
        reviewed_english=reviewed_en,
        source_fingerprint=src_fp,
        translation_fingerprint=tr_fp,
        reviewed_source_fingerprint=reviewed_src_fp,
        reviewed_translation_fingerprint=reviewed_tr_fp,
        reason=reason,
    )


def approvals_from_translation_diff(
    owner: str,
    *,
    base_english: Mapping[str, Any],
    base_locale: Mapping[str, Any],
    submitted_locale: Mapping[str, Any],
) -> list[ReviewApproval]:
    """Build version-bound approvals only for translations added or changed vs the base locale.

    Formatting-only changes and unchanged values do not emit approvals.
    """
    approvals: list[ReviewApproval] = []
    for key in sorted(submitted_locale):
        if key not in base_english:
            continue
        submitted_val = submitted_locale[key]
        try:
            submitted_fp = message_fingerprint(submitted_val)
            base_en = canonical_message(base_english[key])
        except ValueError:
            continue
        if key in base_locale:
            try:
                if message_fingerprint(base_locale[key]) == submitted_fp:
                    continue
            except ValueError:
                pass
        approvals.append(
            ReviewApproval(
                owner=owner,
                key=key,
                reviewed_english=base_en,
                source_fingerprint=message_fingerprint(base_en),
                translation_fingerprint=submitted_fp,
            )
        )
    return approvals


def reconcile_approvals(
    owner: str,
    *,
    english_entries: Mapping[str, Any],
    locale_entries: Mapping[str, Any],
    existing_records: Mapping[str, ReviewRecord],
    approvals: Sequence[ReviewApproval],
) -> tuple[dict[str, ReviewRecord], list[ApprovalOutcome]]:
    """Reconcile persisted review approvals against current English and locale catalogs.

    - Deleting a translation clears its review record.
    - Formatting-only edits preserve existing approvals because fingerprints are canonical.
    - If English changed since review, preserve the reviewed English baseline so the
      submitted wording remains outdated with an accurate diff.
    - If the translation changed concurrently, discard the stale approval.
    - If multiple conflicting approvals target the same key, treat them as ambiguous and
      leave the entry queued for review.
    - Never downgrade an already-current record with an older mismatched-English approval.
    """
    updated = {key: record for key, record in existing_records.items() if key in locale_entries}
    outcomes: list[ApprovalOutcome] = []

    by_key: dict[str, list[ReviewApproval]] = {}
    for approval in approvals:
        if approval.owner == owner:
            by_key.setdefault(approval.key, []).append(approval)

    for key in sorted(by_key):
        key_approvals = by_key[key]
        invalid = [a for a in key_approvals if not a.is_consistent()]
        if invalid:
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.INVALID,
                    detail="Approval has invalid or inconsistent fingerprints",
                )
            )
            continue

        distinct = {(a.source_fingerprint, a.translation_fingerprint): a for a in key_approvals}
        if len(distinct) > 1:
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.AMBIGUOUS,
                    detail="Conflicting review approvals for the same key; queued for review",
                )
            )
            continue

        approval = next(iter(distinct.values()))

        if key not in english_entries:
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.ENGLISH_MISSING,
                    detail="English key no longer exists; approval discarded",
                )
            )
            continue

        if key not in locale_entries:
            updated.pop(key, None)
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.TRANSLATION_MISSING,
                    detail="Translation was deleted; review record cleared",
                )
            )
            continue

        try:
            cur_src_fp = message_fingerprint(english_entries[key])
            cur_tr_fp = message_fingerprint(locale_entries[key])
        except ValueError:
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.INVALID,
                    detail="Current catalog entry is not a valid string or plural message",
                )
            )
            continue

        if approval.translation_fingerprint != cur_tr_fp:
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.TRANSLATION_CHANGED,
                    detail="Translation changed since approval; stale approval discarded",
                )
            )
            continue

        new_record = ReviewRecord(
            reviewed_english=canonical_message(approval.reviewed_english),
            source_fingerprint=approval.source_fingerprint,
            translation_fingerprint=approval.translation_fingerprint,
        )

        if approval.source_fingerprint == cur_src_fp:
            updated[key] = new_record
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.ACCEPTED,
                    detail="Approval matches current English and translation",
                )
            )
            continue

        existing = updated.get(key)
        if (
            existing is not None
            and existing.is_consistent()
            and existing.translation_fingerprint == cur_tr_fp
        ):
            outcomes.append(
                ApprovalOutcome(
                    owner=owner,
                    key=key,
                    status=ApprovalStatus.STALE_SUPERSEDED,
                    detail="Existing review for this translation retained; stale approval ignored",
                )
            )
            continue

        updated[key] = new_record
        outcomes.append(
            ApprovalOutcome(
                owner=owner,
                key=key,
                status=ApprovalStatus.ENGLISH_CHANGED,
                detail="English changed since reviewed baseline; preserved as outdated",
            )
        )

    return updated, outcomes


def evaluate_owner_freshness(
    owner: str,
    *,
    english_file: Path,
    locale_file: Path,
    metadata_file: Path,
    english_entries: Mapping[str, Any],
    locale_entries: Mapping[str, Any],
    review_records: Mapping[str, ReviewRecord] | None = None,
    invariant_keys: set[str] | frozenset[str] = frozenset(),
    metadata_error: str | None = None,
) -> OwnerFreshnessReport:
    """Compute per-owner freshness classification, coverage, and freshness totals."""
    records = review_records if review_records is not None else {}
    translatable_english = {k: v for k, v in english_entries.items() if k not in invariant_keys}
    filtered_locale = {k: v for k, v in locale_entries.items() if k not in invariant_keys}
    filtered_records = {k: v for k, v in records.items() if k not in invariant_keys}

    all_keys = sorted(set(translatable_english) | set(filtered_locale) | set(filtered_records))
    entries = tuple(
        classify_entry(
            owner,
            key,
            translatable_english.get(key),
            filtered_locale.get(key),
            filtered_records.get(key),
            record_error=metadata_error,
        )
        for key in all_keys
    )

    english_total = len(translatable_english)
    current = sum(1 for e in entries if e.state is FreshnessState.CURRENT)
    outdated = sum(1 for e in entries if e.state is FreshnessState.OUTDATED)
    missing = sum(1 for e in entries if e.state is FreshnessState.MISSING)
    obsolete = sum(1 for e in entries if e.state is FreshnessState.OBSOLETE)
    present = current + outdated

    return OwnerFreshnessReport(
        owner=owner,
        english_file=english_file,
        locale_file=locale_file,
        metadata_file=metadata_file,
        entries=entries,
        english_total=english_total,
        present=present,
        current=current,
        outdated=outdated,
        missing=missing,
        obsolete=obsolete,
        metadata_error=metadata_error,
    )
