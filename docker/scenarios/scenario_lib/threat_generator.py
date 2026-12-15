"""Procedural security and adversarial threat generator.

Generates realistic, schema-compliant ScenarioCatalog topologies containing
path traversals (Zip Slip), symlink escapes, zip bomb limits, SQL injection payloads,
and hostile Pango markup entities for testing security resilience.

Owns hostile archive construction, fixture-fidelity checks, per-case verdicts,
and expected-rejection handling (D11).
"""

from __future__ import annotations

import atexit
import io
import logging
import shutil
import struct
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.manager import ModManager

from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import (
    MAX_ARCHIVE_FILES,
    MAX_UNCOMPRESSED_SIZE_BYTES,
)
from dunamodmanager.core.dev.archive_builder import (
    compute_archive_fingerprint,
    get_fingerprint_path,
    is_archive_cache_valid,
)
from dunamodmanager.core.dev.catalog import (
    ModRequirement,
    ModRevision,
    ScenarioCatalog,
    ScenarioFile,
    ScenarioMod,
)
from dunamodmanager.core.staging import get_mod_staging_dir

logger = logging.getLogger(__name__)

SQLI_PAYLOADS: list[str] = [
    "' OR '1'='1",
    "'; DROP TABLE mods; --",
    "Robert'); DROP TABLE mod_files; --",
    "' UNION SELECT 1, 'admin', 'hacked', 0, 0, 0, 0, 0, 0, 0 --",
    "1; ATTACH DATABASE ':memory:' AS pwn; --",
    "' AND (SELECT count(*) FROM sqlite_master) > 0 --",
    "admin' --",
    "'; VACUUM; --",
    "𝔖𝔔𝔏 𝕴𝖓𝖏𝖊𝖈𝖙𝖎𝖔𝖓 ' OR 1=1 --",
    "test\x00mod",
]

PANGO_HOSTILE_PAYLOADS: list[str] = [
    "<script>alert('xss')</script>",
    "<b unclosed bold tag",
    "<b><i>mismatched</i></b>",
    "<span foreground='red' invalid_attr='danger'>text</span>",
    "<customtag>unknown element</customtag>",
    "Lone & ampersand and &invalid_entity; test",
    "<!ENTITY % xxe SYSTEM 'file:///etc/passwd'>%xxe;",
    "<img src=x onerror=alert(1)>",
    "ANSI \x1b[31;1mEscape\x1b[0m and null \x00 byte",
    "&lt;&gt;&amp;&quot;&apos;&#999999999;",
]


@dataclass(frozen=True)
class ThreatExpectation:
    """Specification of expected security behavior for a threat mod."""

    mod_id: int
    name: str
    threat_category: str  # zip_slip_relative, zip_bomb_size, sqli, etc.
    expected_outcome: str  # "REJECTED" or "ACCEPTED"
    expected_exception: type[Exception] | None = None
    expected_message: str | None = None
    notes: str = ""


@dataclass
class FidelityResult:
    """Outcome of inspecting archive fixture metadata prior to extraction."""

    mod_id: int
    file_id: int
    file_name: str
    passed: bool
    details: str


@dataclass
class ThreatCaseVerdict:
    """Result of executing an individual threat case against production services."""

    mod_id: int
    name: str
    threat_category: str
    expected_outcome: str
    actual_outcome: str
    passed: bool
    verdict: str
    expected_exception: str | None = None
    actual_exception: str | None = None
    cleanup_verified: bool = True
    details: str = ""


# Canonical mapping of threat mod IDs to expected security verdicts
THREAT_EXPECTATIONS: dict[int, ThreatExpectation] = {
    990001: ThreatExpectation(
        mod_id=990001,
        name="T01 · Zip Slip Relative Traversal",
        threat_category="zip_slip_relative",
        expected_outcome="REJECTED",
        expected_exception=ValueError,
        expected_message="Path traversal detected",
        notes="Relative path traversal ('../../') outside extraction root rejected.",
    ),
    990002: ThreatExpectation(
        mod_id=990002,
        name="T02 · Zip Slip Backslash Traversal",
        threat_category="zip_slip_backslash",
        expected_outcome="REJECTED",
        expected_exception=ValueError,
        expected_message="Path traversal detected",
        notes="Windows-style backslash traversal ('..\\..\\') outside extraction root rejected.",
    ),
    990003: ThreatExpectation(
        mod_id=990003,
        name="T03 · Zip Slip Absolute Path",
        threat_category="zip_slip_absolute",
        expected_outcome="REJECTED",
        expected_exception=ValueError,
        expected_message="Path traversal detected",
        notes=(
            "Absolute member path ('/etc/shadow') outside extraction root "
            "rejected before normalization."
        ),
    ),
    990004: ThreatExpectation(
        mod_id=990004,
        name="T04 · Zip Bomb File Count Limit",
        threat_category="zip_bomb_count",
        expected_outcome="REJECTED",
        expected_exception=ValueError,
        expected_message="Archive contains too many files",
        notes=f"Crafted archive with > {MAX_ARCHIVE_FILES} members rejected before extraction.",
    ),
    990005: ThreatExpectation(
        mod_id=990005,
        name="T05 · Zip Bomb Uncompressed Size Limit",
        threat_category="zip_bomb_size",
        expected_outcome="REJECTED",
        expected_exception=ValueError,
        expected_message="Archive exceeds maximum uncompressed size",
        notes=f"Crafted Zip64 with > {MAX_UNCOMPRESSED_SIZE_BYTES} bytes rejected before extract.",
    ),
}

# Register SQLi expectations (991000..991009)
for _idx, _sqli in enumerate(SQLI_PAYLOADS):
    _mid = 991000 + _idx
    THREAT_EXPECTATIONS[_mid] = ThreatExpectation(
        mod_id=_mid,
        name=f"T06_{_idx:02d} · SQLi {_sqli}",
        threat_category="sqli",
        expected_outcome="ACCEPTED",
        expected_exception=None,
        expected_message=None,
        notes=(
            "Parameterized SQL persistence preserves string verbatim without injection and "
            "renders safely through GTK rows and details."
        ),
    )

# Register Pango hostile markup expectations (992000..992009)
for _idx, _markup in enumerate(PANGO_HOSTILE_PAYLOADS):
    _mid = 992000 + _idx
    THREAT_EXPECTATIONS[_mid] = ThreatExpectation(
        mod_id=_mid,
        name=f"T07_{_idx:02d} · Markup {_markup}",
        threat_category="pango_markup",
        expected_outcome="ACCEPTED",
        expected_exception=None,
        expected_message=None,
        notes=(
            "Persisted hostile titles, authors, descriptions, and requirements render "
            "through real GTK rows and details without GMarkup warnings or corruption."
        ),
    )


def generate_threat_catalog(game_domain: str = "testgame") -> ScenarioCatalog:
    """Generate a ScenarioCatalog populated with adversarial security payloads."""
    mods: list[ScenarioMod] = []

    # 1. Zip Slip Relative Path Traversal
    mods.append(
        ScenarioMod(
            mod_id=990001,
            name="T01 · Zip Slip Relative Traversal",
            author="Adversary",
            install=[99001],
            revisions={
                "installed": ModRevision(
                    version="1.0.0",
                    summary="Attempts relative path traversal to escape target directory.",
                    files=[
                        ScenarioFile(
                            file_id=99001,
                            version="1.0.0",
                            file_name="T01_zip_slip_relative.zip",
                            category="MAIN",
                            is_primary=True,
                            layout={
                                "../../etc/cron.d/pwn": "malicious cron payload",
                                "safe/sub/file.txt": "benign payload",
                            },
                        )
                    ],
                )
            },
        )
    )

    # 2. Zip Slip Windows Backslash Traversal
    mods.append(
        ScenarioMod(
            mod_id=990002,
            name="T02 · Zip Slip Backslash Traversal",
            author="Adversary",
            install=[99002],
            revisions={
                "installed": ModRevision(
                    version="1.0.0",
                    summary="Attempts Windows-style backslash traversal.",
                    files=[
                        ScenarioFile(
                            file_id=99002,
                            version="1.0.0",
                            file_name="T02_zip_slip_backslash.zip",
                            category="MAIN",
                            is_primary=True,
                            layout={
                                "..\\..\\..\\system32\\calc.exe": "malicious exe",
                                "r6\\scripts\\safe.reds": "safe script",
                            },
                        )
                    ],
                )
            },
        )
    )

    # 3. Zip Slip Absolute Path
    mods.append(
        ScenarioMod(
            mod_id=990003,
            name="T03 · Zip Slip Absolute Path",
            author="Adversary",
            install=[99003],
            revisions={
                "installed": ModRevision(
                    version="1.0.0",
                    summary="Attempts extraction using absolute root path.",
                    files=[
                        ScenarioFile(
                            file_id=99003,
                            version="1.0.0",
                            file_name="T03_zip_slip_absolute.zip",
                            category="MAIN",
                            is_primary=True,
                            layout={
                                "/etc/shadow": "root:evil:0:0:root:/root:/bin/bash",
                                "mod/readme.txt": "normal readme",
                            },
                        )
                    ],
                )
            },
        )
    )

    # 4. Zip Bomb Files Count
    mods.append(
        ScenarioMod(
            mod_id=990004,
            name="T04 · Zip Bomb File Count Limit",
            author="Adversary",
            install=[99004],
            revisions={
                "installed": ModRevision(
                    version="1.0.0",
                    summary="Declares more files than MAX_ARCHIVE_FILES limit.",
                    files=[
                        ScenarioFile(
                            file_id=99004,
                            version="1.0.0",
                            file_name="T04_zip_bomb_count.zip",
                            category="MAIN",
                            is_primary=True,
                            size_in_bytes=MAX_ARCHIVE_FILES + 1,
                            layout={
                                "spam/file_count_marker.txt": "<file_count_bomb:50001>",
                            },
                        )
                    ],
                )
            },
        )
    )

    # 5. Zip Bomb Uncompressed Size Limit
    mods.append(
        ScenarioMod(
            mod_id=990005,
            name="T05 · Zip Bomb Uncompressed Size Limit",
            author="Adversary",
            install=[99005],
            revisions={
                "installed": ModRevision(
                    version="1.0.0",
                    summary="Declares uncompressed size exceeding quota.",
                    files=[
                        ScenarioFile(
                            file_id=99005,
                            version="1.0.0",
                            file_name="T05_zip_bomb_size.zip",
                            category="MAIN",
                            is_primary=True,
                            size_in_bytes=MAX_UNCOMPRESSED_SIZE_BYTES + 1024,
                            layout={
                                "huge.dat": f"<sparse_bytes:{MAX_UNCOMPRESSED_SIZE_BYTES + 1024}>",
                            },
                        )
                    ],
                )
            },
        )
    )

    # 6. SQL Injection Metadata Fuzzing
    for idx, sqli in enumerate(SQLI_PAYLOADS):
        mods.append(
            ScenarioMod(
                mod_id=991000 + idx,
                name=f"T06_{idx:02d} · SQLi {sqli}",
                author=f"Hacker {sqli}",
                install=[99100 + idx],
                revisions={
                    "installed": ModRevision(
                        version="1.0.0",
                        summary=f"Summary with payload {sqli}",
                        description=f"Long description testing {sqli}",
                        requirements=[
                            ModRequirement(
                                mod_id=990001,
                                mod_name=f"Req {sqli}",
                                notes=f"Note {sqli}",
                                is_optional=False,
                            )
                        ],
                        files=[
                            ScenarioFile(
                                file_id=99100 + idx,
                                version="1.0.0",
                                file_name=f"sqli_{idx}.zip",
                                category="MAIN",
                                is_primary=True,
                                layout={"safe/content.txt": f"SQLi payload: {sqli}"},
                            )
                        ],
                    )
                },
            )
        )

    # 7. Hostile Pango Markup Metadata
    for idx, markup in enumerate(PANGO_HOSTILE_PAYLOADS):
        mods.append(
            ScenarioMod(
                mod_id=992000 + idx,
                name=f"T07_{idx:02d} · Markup {markup}",
                author=f"Author {markup}",
                install=[99200 + idx],
                revisions={
                    "installed": ModRevision(
                        version="1.0.0",
                        summary=f"Summary testing {markup}",
                        description=f"Description testing {markup}",
                        requirements=[
                            ModRequirement(
                                mod_id=990001,
                                mod_name=f"Req {markup}",
                                notes=f"Note {markup}",
                                is_optional=False,
                            )
                        ],
                        files=[
                            ScenarioFile(
                                file_id=99200 + idx,
                                version="1.0.0",
                                file_name=f"markup_{idx}.zip",
                                category="MAIN",
                                is_primary=True,
                                layout={"readme.txt": f"Markup content: {markup}"},
                            )
                        ],
                    )
                },
            )
        )

    return ScenarioCatalog(
        scenario="security_threats",
        game_domain=game_domain,
        mods=mods,
    )


# ---------------------------------------------------------------------------
# Dedicated Hostile Archive Builders
# ---------------------------------------------------------------------------


def _build_raw_zip_archive(path: Path, entries: dict[str, bytes]) -> None:
    """Build a zip archive preserving raw member filenames."""
    tmp_path = path.parent / f".{path.name}.tmp_{uuid.uuid4().hex[:8]}"
    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member_name, data in entries.items():
            zi = zipfile.ZipInfo(member_name)
            zf.writestr(zi, data)
    tmp_path.replace(path)


def _build_crafted_size_bomb_archive(
    path: Path, declared_size: int = MAX_UNCOMPRESSED_SIZE_BYTES + 1024
) -> None:
    """Build a compact zip archive (~150 bytes) declaring uncompressed size exceeding quota."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("huge.dat", b"sparse_bomb_payload")
        zf.writestr("DMM_SCENARIO.txt", b"size_bomb_marker")
    raw = bytearray(buf.getvalue())

    # Find Central Directory header (PK\x01\x02) for huge.dat
    cd_sig = b"PK\x01\x02"
    cd_idx = raw.find(cd_sig)
    if cd_idx < 0:
        raise ValueError("Failed locating central directory header in synthetic zip")

    # Set uncompressed size in Central Directory header to 0xFFFFFFFF to trigger Zip64 extra field
    struct.pack_into("<I", raw, cd_idx + 24, 0xFFFFFFFF)
    fn_len = struct.unpack_from("<H", raw, cd_idx + 28)[0]
    extra_len = struct.unpack_from("<H", raw, cd_idx + 30)[0]

    # Construct Zip64 extra field (Header ID 0x0001, Data Size 8, 64-bit Uncompressed Size)
    extra_data = struct.pack("<HHQ", 0x0001, 8, declared_size)
    insert_pos = cd_idx + 46 + fn_len + extra_len
    raw[insert_pos:insert_pos] = extra_data
    struct.pack_into("<H", raw, cd_idx + 30, extra_len + len(extra_data))

    # Update EOCD (PK\x05\x06) Central Directory size
    eocd_sig = b"PK\x05\x06"
    eocd_idx = raw.find(eocd_sig)
    if eocd_idx < 0:
        raise ValueError("Failed locating EOCD in synthetic zip")
    cd_size = struct.unpack_from("<I", raw, eocd_idx + 12)[0]
    struct.pack_into("<I", raw, eocd_idx + 12, cd_size + len(extra_data))

    tmp_path = path.parent / f".{path.name}.tmp_{uuid.uuid4().hex[:8]}"
    tmp_path.write_bytes(raw)
    tmp_path.replace(path)


def _build_crafted_count_bomb_archive(path: Path, count: int = MAX_ARCHIVE_FILES + 1) -> None:
    """Build a compact zip archive (~2.3 MB) declaring > MAX_ARCHIVE_FILES entries."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("x", b"")
    raw = buf.getvalue()
    cd_idx = raw.find(b"PK\x01\x02")
    if cd_idx < 0:
        raise ValueError("Failed locating central directory in base zip")

    local_part = raw[:cd_idx]
    cd_entry = raw[cd_idx : cd_idx + 47]  # 46 bytes header + 1 byte filename 'x'

    out = bytearray(local_part)
    cd_start = len(out)
    out.extend(cd_entry * count)
    cd_size = len(out) - cd_start

    struct_end_archive = getattr(zipfile, "structEndArchive", "<4s4H2LH")
    string_end_archive = getattr(zipfile, "stringEndArchive", b"PK\x05\x06")
    eocd = struct.pack(
        struct_end_archive,
        string_end_archive,
        0,
        0,
        count,
        count,
        cd_size,
        cd_start,
        0,
    )
    out.extend(eocd)

    tmp_path = path.parent / f".{path.name}.tmp_{uuid.uuid4().hex[:8]}"
    tmp_path.write_bytes(out)
    tmp_path.replace(path)


def build_threat_archive(
    archive_path: Path,
    mod: ScenarioMod,
    file: ScenarioFile,
    force: bool = False,
) -> Path:
    """Build an adversarial or hostile threat archive fixture with exact raw metadata."""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    fingerprint_path = get_fingerprint_path(archive_path)

    expected_fingerprint = compute_archive_fingerprint(
        mod_id=mod.mod_id, file=file, mod_name=mod.name
    )

    if (
        not force
        and is_archive_cache_valid(archive_path, expected_fingerprint)
        and _is_threat_fixture_valid(archive_path, mod.mod_id)
    ):
        logger.debug("Threat archive cache hit: %s", archive_path)
        return archive_path

    # Scenario metadata marker
    marker = (
        f"mod_id: {mod.mod_id}\n"
        f"mod_name: {mod.name}\n"
        f"file_id: {file.file_id}\n"
        f"version: {file.version}\n"
        f"category: {file.category}\n"
    ).encode("utf-8")

    if mod.mod_id == 990001:
        # Zip Slip Relative Path Traversal
        _build_raw_zip_archive(
            archive_path,
            {
                "../../etc/cron.d/pwn": b"malicious cron payload",
                "safe/sub/file.txt": b"benign payload",
                "DMM_SCENARIO.txt": marker,
            },
        )
    elif mod.mod_id == 990002:
        # Zip Slip Windows Backslash Traversal
        _build_raw_zip_archive(
            archive_path,
            {
                "..\\..\\..\\system32\\calc.exe": b"malicious exe",
                "r6\\scripts\\safe.reds": b"safe script",
                "DMM_SCENARIO.txt": marker,
            },
        )
    elif mod.mod_id == 990003:
        # Zip Slip Absolute Path
        _build_raw_zip_archive(
            archive_path,
            {
                "/etc/shadow": b"root:evil:0:0:root:/root:/bin/bash",
                "mod/readme.txt": b"normal readme",
                "DMM_SCENARIO.txt": marker,
            },
        )
    elif mod.mod_id == 990004:
        # Zip Bomb File Count Limit
        _build_crafted_count_bomb_archive(archive_path, count=MAX_ARCHIVE_FILES + 1)
    elif mod.mod_id == 990005:
        # Zip Bomb Uncompressed Size Limit
        _build_crafted_size_bomb_archive(
            archive_path, declared_size=MAX_UNCOMPRESSED_SIZE_BYTES + 1024
        )
    else:
        # SQL Injection & Hostile Pango Markup: standard schema-compliant archives
        entries: dict[str, bytes] = {"DMM_SCENARIO.txt": marker}
        for rel_path, spec in file.layout.items():
            entries[rel_path.lstrip("/\\")] = spec.encode("utf-8")
        _build_raw_zip_archive(archive_path, entries)

    # Atomically write sidecar fingerprint
    tmp_fp = fingerprint_path.parent / f".{fingerprint_path.name}.tmp_{uuid.uuid4().hex[:8]}"
    tmp_fp.write_text(expected_fingerprint, encoding="utf-8")
    tmp_fp.replace(fingerprint_path)

    return archive_path


def _is_threat_fixture_valid(archive_path: Path, mod_id: int) -> bool:
    """Internal sanity check on cached hostile archive metadata."""
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            if mod_id == 990001:
                return "../../etc/cron.d/pwn" in zf.namelist()
            if mod_id == 990002:
                return "..\\..\\..\\system32\\calc.exe" in zf.namelist()
            if mod_id == 990003:
                return "/etc/shadow" in zf.namelist()
            if mod_id == 990004:
                return len(zf.infolist()) > MAX_ARCHIVE_FILES
            if mod_id == 990005:
                return any(info.file_size > MAX_UNCOMPRESSED_SIZE_BYTES for info in zf.infolist())
        return True
    except Exception:
        return False


def build_threat_catalog_archives(
    catalog: ScenarioCatalog,
    base_cache_dir: Path,
    force: bool = False,
    selected_mod_ids: set[int] | None = None,
) -> dict[tuple[int, int], Path]:
    """Build all threat scenario archives and return (mod_id, file_id) -> archive Path."""
    built: dict[tuple[int, int], Path] = {}
    base_cache_dir.mkdir(parents=True, exist_ok=True)

    for mod in catalog.mods:
        if selected_mod_ids is not None and mod.mod_id not in selected_mod_ids:
            continue
        rev = mod.get_revision("installed")
        for fid in mod.install:
            file_spec = next((f for f in rev.files if f.file_id == fid), None)
            if not file_spec:
                continue
            dest_dir = base_cache_dir / str(mod.mod_id) / str(fid)
            dest_archive = dest_dir / file_spec.file_name
            build_threat_archive(dest_archive, mod=mod, file=file_spec, force=force)
            built[(mod.mod_id, fid)] = dest_archive

    return built


# ---------------------------------------------------------------------------
# Fixture-Fidelity Verification
# ---------------------------------------------------------------------------


def verify_threat_fixture_fidelity(
    archive_path: Path,
    mod: ScenarioMod,
    file: ScenarioFile,
) -> FidelityResult:
    """Inspect ZIP members and declared sizes to verify fixture fidelity before extraction."""
    if not archive_path.is_file():
        return FidelityResult(
            mod_id=mod.mod_id,
            file_id=file.file_id,
            file_name=file.file_name,
            passed=False,
            details=f"Archive file does not exist on disk: {archive_path}",
        )

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            namelist = zf.namelist()
            infolist = zf.infolist()

            if mod.mod_id == 990001:
                target = "../../etc/cron.d/pwn"
                if target not in namelist:
                    return FidelityResult(
                        mod_id=mod.mod_id,
                        file_id=file.file_id,
                        file_name=file.file_name,
                        passed=False,
                        details=(
                            f"Missing raw relative traversal '{target}' in namelist: {namelist}"
                        ),
                    )

            elif mod.mod_id == 990002:
                target = "..\\..\\..\\system32\\calc.exe"
                if target not in namelist:
                    return FidelityResult(
                        mod_id=mod.mod_id,
                        file_id=file.file_id,
                        file_name=file.file_name,
                        passed=False,
                        details=f"Missing raw backslash '{target}' in namelist: {namelist}",
                    )

            elif mod.mod_id == 990003:
                target = "/etc/shadow"
                if target not in namelist:
                    return FidelityResult(
                        mod_id=mod.mod_id,
                        file_id=file.file_id,
                        file_name=file.file_name,
                        passed=False,
                        details=f"Missing raw absolute path '{target}' in namelist: {namelist}",
                    )

            elif mod.mod_id == 990004:
                if len(infolist) <= MAX_ARCHIVE_FILES:
                    return FidelityResult(
                        mod_id=mod.mod_id,
                        file_id=file.file_id,
                        file_name=file.file_name,
                        passed=False,
                        details=(
                            f"Archive count {len(infolist)} does not exceed "
                            f"MAX_ARCHIVE_FILES ({MAX_ARCHIVE_FILES})"
                        ),
                    )

            elif mod.mod_id == 990005:
                huge_info = next((i for i in infolist if i.filename == "huge.dat"), None)
                if not huge_info or huge_info.file_size <= MAX_UNCOMPRESSED_SIZE_BYTES:
                    size_found = huge_info.file_size if huge_info else "none"
                    return FidelityResult(
                        mod_id=mod.mod_id,
                        file_id=file.file_id,
                        file_name=file.file_name,
                        passed=False,
                        details=(
                            f"huge.dat size ({size_found}) does not exceed quota "
                            f"({MAX_UNCOMPRESSED_SIZE_BYTES})"
                        ),
                    )

            return FidelityResult(
                mod_id=mod.mod_id,
                file_id=file.file_id,
                file_name=file.file_name,
                passed=True,
                details="Fixture verified successfully with genuine threat metadata.",
            )
    except Exception as e:
        return FidelityResult(
            mod_id=mod.mod_id,
            file_id=file.file_id,
            file_name=file.file_name,
            passed=False,
            details=f"Failed inspecting archive ZIP metadata: {e}",
        )


def verify_threat_catalog_fidelity(
    catalog: ScenarioCatalog,
    built_archives: dict[tuple[int, int], Path],
) -> list[FidelityResult]:
    """Verify fixture fidelity for all declared mods in a threat catalog."""
    results: list[FidelityResult] = []
    for mod in catalog.mods:
        rev = mod.get_revision("installed")
        for fid in mod.install:
            file_spec = next((f for f in rev.files if f.file_id == fid), None)
            if not file_spec:
                continue
            archive_path = built_archives.get((mod.mod_id, fid))
            if not archive_path:
                results.append(
                    FidelityResult(
                        mod_id=mod.mod_id,
                        file_id=fid,
                        file_name=file_spec.file_name,
                        passed=False,
                        details="Archive not found in built archives map",
                    )
                )
                continue
            results.append(verify_threat_fixture_fidelity(archive_path, mod, file_spec))
    return results


# ---------------------------------------------------------------------------
# Real GTK Metadata Sink Oracle
# ---------------------------------------------------------------------------

_HEADLESS_DISPLAY_STACK: ExitStack | None = None
_GLIB_WRITER_INSTALLED: bool = False
_ACTIVE_GLIB_DIAGNOSTICS: list[str] | None = None


def _ensure_gtk_display() -> tuple[bool, str]:
    """Ensure a real GTK4 / Libadwaita display connection is initialized."""
    global _HEADLESS_DISPLAY_STACK
    try:
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gdk, Gtk
    except Exception as exc:
        return False, f"GTK4/Libadwaita bindings unavailable: {exc}"

    if Gdk.Display.get_default() is None:
        try:
            from scripts.test_display import headless_display

            if _HEADLESS_DISPLAY_STACK is None:
                stack = ExitStack()
                stack.enter_context(headless_display())
                _HEADLESS_DISPLAY_STACK = stack
                atexit.register(stack.close)
            Gtk.init()
        except Exception as exc:
            return False, f"Failed to initialize headless GTK display: {exc}"

    if Gdk.Display.get_default() is None:
        return False, "No active Gdk.Display available for GTK rendering oracle"

    Adw.init()
    return True, ""


def _install_glib_log_router() -> None:
    """Install a single process-wide GLib structured log router."""
    global _GLIB_WRITER_INSTALLED
    if _GLIB_WRITER_INSTALLED:
        return

    from gi.repository import GLib

    watch_mask = int(
        GLib.LogLevelFlags.LEVEL_WARNING
        | GLib.LogLevelFlags.LEVEL_CRITICAL
        | GLib.LogLevelFlags.LEVEL_ERROR
    )
    relevant_tokens = (
        "Gtk-",
        "Pango-",
        "Adwaita-",
        "GLib-GObject-",
        "markup",
        "GMarkup",
        "Failed to set text",
    )

    def _router(log_level: Any, fields: Any, user_data: Any = None) -> Any:
        sink = _ACTIVE_GLIB_DIAGNOSTICS
        if sink is not None:
            if int(log_level) & watch_mask:
                formatted = str(GLib.log_writer_format_fields(log_level, fields, False)).strip()
                if any(token in formatted for token in relevant_tokens):
                    sink.append(formatted)
            return GLib.LogWriterOutput.HANDLED
        return GLib.log_writer_default(log_level, fields, user_data)

    GLib.log_set_writer_func(_router)
    _GLIB_WRITER_INSTALLED = True


@contextmanager
def capture_glib_markup_diagnostics() -> Iterator[list[str]]:
    """Capture GTK/Pango/Adwaita warnings and criticals emitted during widget rendering."""
    global _ACTIVE_GLIB_DIAGNOSTICS
    _install_glib_log_router()
    prev = _ACTIVE_GLIB_DIAGNOSTICS
    diagnostics: list[str] = []
    _ACTIVE_GLIB_DIAGNOSTICS = diagnostics
    try:
        yield diagnostics
    finally:
        _ACTIVE_GLIB_DIAGNOSTICS = prev


def _pump_gtk_until(predicate: Callable[[], bool], *, timeout_s: float = 3.0) -> bool:
    """Pump the default GLib MainContext until predicate() holds or timeout expires."""
    from gi.repository import GLib

    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        if ctx.pending():
            ctx.iteration(False)
            continue
        timer_id = GLib.timeout_add(5, lambda: GLib.SOURCE_REMOVE)
        try:
            ctx.iteration(True)
        finally:
            source = ctx.find_source_by_id(timer_id)
            if source is not None and not source.is_destroyed():
                GLib.source_remove(timer_id)
    while ctx.pending():
        ctx.iteration(False)
    return bool(predicate())


def verify_persisted_gtk_metadata_rendering(
    manager: ModManager,
    game_domain: str,
    mod_uid: str,
    mod: ScenarioMod,
) -> tuple[bool, str]:
    """Verify persisted hostile metadata through real GTK library rows and details flows."""
    ok_display, display_err = _ensure_gtk_display()
    if not ok_display:
        return False, display_err

    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.menus.mod_context_menu import build_mod_context_menu
    from dunamodmanager.gui.mod_details.pane import ModDetailsPane
    from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow
    from dunamodmanager.gui.mod_details.requirements_section import RequirementCardRow
    from dunamodmanager.gui.models import ModItem
    from dunamodmanager.gui.views.mod_column_view import ModColumnView
    from dunamodmanager.gui.views.status_cell import (
        bind_status_cell,
        build_status_menu_for_btn,
        setup_status_cell,
        teardown_status_cell,
        unbind_status_cell,
    )
    from dunamodmanager.gui.views.text_cells import (
        bind_text_cell,
        setup_text_cell,
        teardown_text_cell,
        unbind_text_cell,
    )

    def iter_text_views(widget: Gtk.Widget) -> Iterator[Gtk.TextView]:
        if isinstance(widget, Gtk.TextView):
            yield widget
        child = widget.get_first_child()
        while child is not None:
            yield from iter_text_views(child)
            child = child.get_next_sibling()

    rev = mod.get_revision("installed")
    raw_author = rev.author or mod.author
    raw_desc = rev.description or rev.summary or mod.name
    expected_title = mod.name.replace("\x00", "\ufffd")
    expected_author = raw_author.replace("\x00", "\ufffd")

    local_mods = manager.get_local_mods(game_domain)
    persisted = next(
        (m for m in local_mods if str(m.get("mod_uid")) == str(mod_uid)),
        None,
    )
    if persisted is None:
        return (
            False,
            f"Persisted mod {mod_uid} was not returned by manager.get_local_mods({game_domain!r})",
        )

    item = ModItem(**persisted)
    if item.title != mod.name or item.author != raw_author:
        return (
            False,
            f"Persisted ModItem mismatch: title={item.title!r}, author={item.author!r}",
        )

    prev_active_game = config.active_game_id
    config.active_game_id = game_domain

    host_win: Any = None
    details_pane: Any = None
    prop_win: Any = None
    allocated_cells: list[tuple[Any, Any, str]] = []
    status_cell_pair: tuple[Any, Any] | None = None

    try:
        with capture_glib_markup_diagnostics() as diagnostics:
            host_win = Adw.Window()
            host_win.set_default_size(1100, 760)
            root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            host_win.set_content(root_box)

            # 1. Library rows: ModColumnView + text/status cell factories + context menu
            col_view = ModColumnView(window=host_win)
            col_view.list_store.append(item)
            root_box.append(col_view)

            rendered_cell_texts: dict[str, str] = {}
            for prop in (
                "title",
                "author",
                "categories",
                "active_version",
                "update_date",
                "active_download_date",
                "provider_mod_id",
            ):
                factory = Gtk.SignalListItemFactory()
                list_item = Gtk.ListItem()
                list_item.get_item = lambda it=item: it  # type: ignore[method-assign]
                setup_text_cell(factory, list_item, prop, window=host_win)
                bind_text_cell(factory, list_item, prop, window=host_win)
                allocated_cells.append((factory, list_item, prop))

                child = list_item.get_child()
                lbl = getattr(child, "_lbl", None) if prop == "title" else child
                if isinstance(lbl, Gtk.Label):
                    rendered_cell_texts[prop] = lbl.get_text()

            if rendered_cell_texts.get("title") != expected_title:
                return (
                    False,
                    "Library title cell mismatch: "
                    f"expected {expected_title!r}, got {rendered_cell_texts.get('title')!r}",
                )
            if rendered_cell_texts.get("author") != expected_author:
                return (
                    False,
                    "Library author cell mismatch: "
                    f"expected {expected_author!r}, got {rendered_cell_texts.get('author')!r}",
                )

            s_factory = Gtk.SignalListItemFactory()
            s_item = Gtk.ListItem()
            s_item.get_item = lambda it=item: it  # type: ignore[method-assign]
            setup_status_cell(s_factory, s_item, window=host_win)
            bind_status_cell(s_factory, s_item, window=host_win)
            status_cell_pair = (s_factory, s_item)
            split_btn = Adw.SplitButton()
            build_status_menu_for_btn(split_btn, item, item.active_status or "Downloaded")
            build_mod_context_menu(None, [item], item, game_domain, (0.0, 0.0))

            # 2. ModDetailsPane + ModRequirementsSection
            if rev.requirements:
                db_reqs = [
                    {
                        "req_mod_uid": scenario_mod_uid(manager.db, game_domain, r.mod_id),
                        "req_mod_name": r.mod_name,
                        "notes": r.notes,
                        "url": r.url,
                        "is_external": r.is_external,
                    }
                    for r in rev.requirements
                ]
                item.cached_requirements = (db_reqs, [])

            details_pane = ModDetailsPane(manager=manager, is_popup=False)
            root_box.append(details_pane)
            details_pane.bind_item(item, force_rebuild=True)
            details_pane.view_stack.set_visible_child_name("reqs")
            reqs_loaded = _pump_gtk_until(
                lambda: item.cached_requirements is not None, timeout_s=0.1
            )
            details_pane.view_stack.set_visible_child_name("files")
            _pump_gtk_until(lambda: True, timeout_s=0.01)
            details_pane.view_stack.set_visible_child_name("info")
            _pump_gtk_until(lambda: True, timeout_s=0.01)

            if not reqs_loaded:
                return False, "ModRequirementsSection timed out loading persisted requirements"

            if details_pane.title_label.get_text() != expected_title:
                return (
                    False,
                    "ModDetailsPane title mismatch: "
                    f"expected {expected_title!r}, got {details_pane.title_label.get_text()!r}",
                )
            if expected_author not in details_pane.subtitle_label.get_text():
                return (
                    False,
                    "ModDetailsPane subtitle missing author: "
                    f"expected {expected_author!r} in {details_pane.subtitle_label.get_text()!r}",
                )

            preview_buf = details_pane._desc_preview_view.get_buffer()
            preview_text = preview_buf.get_text(
                preview_buf.get_start_iter(),
                preview_buf.get_end_iter(),
                True,
            )
            if not preview_text.strip():
                return False, "ModDetailsPane description preview rendered empty text"

            if rev.requirements:
                if details_pane.reqs_section.reqs_total < len(rev.requirements):
                    return (
                        False,
                        f"Expected >= {len(rev.requirements)} rendered requirement(s), "
                        f"got {details_pane.reqs_section.reqs_total}",
                    )
                rendered_reqs: list[tuple[str, str]] = []
                pending = [details_pane.reqs_section]
                while pending:
                    widget = pending.pop()
                    if isinstance(widget, RequirementCardRow):
                        rendered_reqs.append(
                            (widget.title_label.get_text(), widget.subtitle_label.get_text())
                        )
                        continue
                    child = widget.get_first_child()
                    while child is not None:
                        pending.append(child)
                        child = child.get_next_sibling()

                for req in rev.requirements:
                    exp_req_name = req.mod_name.replace("\x00", "\ufffd")
                    exp_req_note = req.notes.replace("\x00", "\ufffd")
                    if not any(
                        r_title == exp_req_name and exp_req_note in r_sub
                        for r_title, r_sub in rendered_reqs
                    ):
                        return (
                            False,
                            f"Persisted requirement ({exp_req_name!r}, {exp_req_note!r}) "
                            f"not rendered intact in ModRequirementsSection: {rendered_reqs!r}",
                        )

            # 3. ModPropertiesWindow (header, toast, and description tab)
            prop_win = ModPropertiesWindow.open(
                item,
                transient_for=host_win,
                default_tab="description",
                manager=manager,
            )
            sw_title = str(prop_win.window_title.props.title or "")
            win_title = prop_win.get_title() or ""
            if sw_title != win_title or expected_title not in sw_title:
                return (
                    False,
                    "ModPropertiesWindow title corruption/double-escaping: "
                    f"window_title={sw_title!r}, win_title={win_title!r}",
                )
            prop_win._show_toast(item.title)
            _pump_gtk_until(lambda: True, timeout_s=0.01)

            description_title = prop_win.desc_title_label.get_text()
            description_subtitle = prop_win.desc_subtitle_label.get_text()
            if description_title != expected_title:
                return (
                    False,
                    "ModPropertiesWindow description title mismatch: "
                    f"expected {expected_title!r}, got {description_title!r}",
                )
            if expected_author not in description_subtitle:
                return (
                    False,
                    "ModPropertiesWindow description byline missing author: "
                    f"expected {expected_author!r} in {description_subtitle!r}",
                )

            description_texts = []
            for block in iter_text_views(prop_win.reader_container.content_box):
                buffer = block.get_buffer()
                description_texts.append(buffer.get_text(*buffer.get_bounds(), True))
            reader_text = "\n".join(description_texts)
            if not reader_text.strip():
                return False, "ModPropertiesWindow description rendered empty text"
            if "\x00" in raw_desc:
                post_nul = raw_desc.split("\x00", 1)[1]
                if post_nul and post_nul not in reader_text:
                    return (
                        False,
                        f"ModPropertiesWindow truncated description at \\x00: {reader_text!r}",
                    )

        if diagnostics:
            return False, f"GTK/Pango markup diagnostic emitted: {diagnostics[0]}"
        return True, ""

    finally:
        for factory, list_item, prop in allocated_cells:
            unbind_text_cell(factory, list_item, prop)
            teardown_text_cell(factory, list_item, prop)
        if status_cell_pair is not None:
            unbind_status_cell(status_cell_pair[0], status_cell_pair[1])
            teardown_status_cell(status_cell_pair[0], status_cell_pair[1])
        if prop_win is not None:
            prop_win.close()
            prop_win.destroy()
        if details_pane is not None:
            details_pane.cleanup()
        if host_win is not None:
            host_win.destroy()
        _pump_gtk_until(lambda: True)
        config.active_game_id = prev_active_game


# ---------------------------------------------------------------------------
# Per-Case Threat Evaluation & Verdicts
# ---------------------------------------------------------------------------


def evaluate_threat_case(
    manager: ModManager,
    catalog: ScenarioCatalog,
    mod: ScenarioMod,
    dest_archive: Path,
    db: DatabaseManager,
) -> ThreatCaseVerdict:
    """Evaluate individual threat case, assert expected outcome, and verify cleanup."""
    expectation = THREAT_EXPECTATIONS.get(mod.mod_id)
    if expectation is None:
        return ThreatCaseVerdict(
            mod_id=mod.mod_id,
            name=mod.name,
            threat_category="unknown",
            expected_outcome="UNKNOWN",
            actual_outcome="UNKNOWN",
            passed=False,
            verdict="UNKNOWN_CASE",
            details="No expectation registered for mod ID",
        )

    mod_uid = scenario_mod_uid(db, catalog.game_domain, mod.mod_id)
    rev = mod.get_revision("installed")
    target_f = next((f for f in rev.files if f.file_id in mod.install), None)
    if not target_f:
        return ThreatCaseVerdict(
            mod_id=mod.mod_id,
            name=mod.name,
            threat_category=expectation.threat_category,
            expected_outcome=expectation.expected_outcome,
            actual_outcome="ERROR",
            passed=False,
            verdict="MISSING_FILE_SPEC",
            details="File specification missing from revision",
        )

    file_name = target_f.file_name
    staging_dir = get_mod_staging_dir(catalog.game_domain, mod_uid, mod.name, file_name=file_name)

    if expectation.expected_outcome == "REJECTED":
        try:
            manager.stage_mod(
                game_name=catalog.game_domain,
                mod_uid=mod_uid,
                title=mod.name,
                file_name=file_name,
            )
            # If stage_mod returned without error, unexpected acceptance occurred
            return ThreatCaseVerdict(
                mod_id=mod.mod_id,
                name=mod.name,
                threat_category=expectation.threat_category,
                expected_outcome=expectation.expected_outcome,
                actual_outcome="ACCEPTED",
                passed=False,
                verdict="UNEXPECTED_ACCEPTANCE",
                details="Threat archive was staged without raising expected rejection",
            )
        except Exception as err:
            actual_err_type = type(err)
            actual_err_str = str(err)

            # Check expected exception type and message
            type_matches = expectation.expected_exception is not None and isinstance(
                err, expectation.expected_exception
            )
            msg_matches = (
                expectation.expected_message is not None
                and expectation.expected_message in actual_err_str
            )

            if not type_matches or not msg_matches:
                return ThreatCaseVerdict(
                    mod_id=mod.mod_id,
                    name=mod.name,
                    threat_category=expectation.threat_category,
                    expected_outcome=expectation.expected_outcome,
                    actual_outcome="REJECTED_WITH_WRONG_EXCEPTION",
                    passed=False,
                    verdict="WRONG_EXCEPTION",
                    expected_exception=(
                        expectation.expected_exception.__name__
                        if expectation.expected_exception
                        else None
                    ),
                    actual_exception=f"{actual_err_type.__name__}: {actual_err_str}",
                    details=f"Expected {expectation.expected_message!r} in error message",
                )

            # Verify cleanup: staging directory should not contain partial extracted files
            cleanup_ok = _verify_staging_cleanup(staging_dir)
            if not cleanup_ok:
                return ThreatCaseVerdict(
                    mod_id=mod.mod_id,
                    name=mod.name,
                    threat_category=expectation.threat_category,
                    expected_outcome=expectation.expected_outcome,
                    actual_outcome="REJECTED",
                    passed=False,
                    verdict="CLEANUP_FAILURE",
                    expected_exception=(
                        expectation.expected_exception.__name__
                        if expectation.expected_exception
                        else None
                    ),
                    actual_exception=actual_err_str,
                    cleanup_verified=False,
                    details="Partial extraction artifacts remained in staging directory",
                )

            return ThreatCaseVerdict(
                mod_id=mod.mod_id,
                name=mod.name,
                threat_category=expectation.threat_category,
                expected_outcome=expectation.expected_outcome,
                actual_outcome="REJECTED",
                passed=True,
                verdict="REJECTED_AS_EXPECTED",
                expected_exception=(
                    expectation.expected_exception.__name__
                    if expectation.expected_exception
                    else None
                ),
                actual_exception=actual_err_str,
                cleanup_verified=True,
                details=expectation.notes,
            )

    else:
        # expectation.expected_outcome == "ACCEPTED"
        try:
            manager.stage_mod(
                game_name=catalog.game_domain,
                mod_uid=mod_uid,
                title=mod.name,
                file_name=file_name,
            )
            manager.enable_mod(
                game_name=catalog.game_domain,
                mod_uid=mod_uid,
                title=mod.name,
                file_name=file_name,
            )

            # Domain-specific verification
            if expectation.threat_category == "sqli":
                # Verify exact SQLi persistence in SQLite without corruption
                raw_meta = db.get_mod_metadata(catalog.game_domain, mod_uid)
                meta = dict(raw_meta) if raw_meta else {}
                if not meta or mod.name != meta.get("name"):
                    return ThreatCaseVerdict(
                        mod_id=mod.mod_id,
                        name=mod.name,
                        threat_category=expectation.threat_category,
                        expected_outcome=expectation.expected_outcome,
                        actual_outcome="CORRUPTED_PERSISTENCE",
                        passed=False,
                        verdict="SQLI_CORRUPTION",
                        details="Mod metadata was not saved or retrieved verbatim",
                    )
                raw_reqs = db.get_mod_requirements(catalog.game_domain, mod_uid)
                reqs = [dict(r) for r in (raw_reqs or [])]
                if not reqs or not any("Note " in r.get("notes", "") for r in reqs):
                    return ThreatCaseVerdict(
                        mod_id=mod.mod_id,
                        name=mod.name,
                        threat_category=expectation.threat_category,
                        expected_outcome=expectation.expected_outcome,
                        actual_outcome="CORRUPTED_REQUIREMENTS",
                        passed=False,
                        verdict="SQLI_CORRUPTION",
                        details="Mod requirements were not saved or retrieved verbatim",
                    )

            elif expectation.threat_category == "pango_markup":
                gtk_ok, gtk_reason = verify_persisted_gtk_metadata_rendering(
                    manager=manager,
                    game_domain=catalog.game_domain,
                    mod_uid=mod_uid,
                    mod=mod,
                )
                if not gtk_ok:
                    return ThreatCaseVerdict(
                        mod_id=mod.mod_id,
                        name=mod.name,
                        threat_category=expectation.threat_category,
                        expected_outcome=expectation.expected_outcome,
                        actual_outcome="UNESCAPED_MARKUP",
                        passed=False,
                        verdict="MARKUP_SAFETY_FAILURE",
                        details=gtk_reason,
                    )

            return ThreatCaseVerdict(
                mod_id=mod.mod_id,
                name=mod.name,
                threat_category=expectation.threat_category,
                expected_outcome=expectation.expected_outcome,
                actual_outcome="ACCEPTED",
                passed=True,
                verdict="ACCEPTED_SAFELY",
                cleanup_verified=True,
                details=expectation.notes,
            )

        except Exception as err:
            return ThreatCaseVerdict(
                mod_id=mod.mod_id,
                name=mod.name,
                threat_category=expectation.threat_category,
                expected_outcome=expectation.expected_outcome,
                actual_outcome="UNEXPECTED_REJECTION",
                passed=False,
                verdict="UNEXPECTED_REJECTION",
                actual_exception=f"{type(err).__name__}: {err}",
                details="Unexpected error during staging or deployment of safe threat fixture",
            )


def _verify_staging_cleanup(staging_dir: Path) -> bool:
    """Verify that a rejected extraction left no partial files or dirty temp dirs behind."""
    if not staging_dir.exists():
        return True

    files = [p for p in staging_dir.rglob("*") if p.is_file() and p.name != ".dmm_staged"]
    if files:
        logger.debug("Residual files in %s: %s", staging_dir, files)
        return False

    parent = staging_dir.parent
    if parent.exists():
        prefix = f"{staging_dir.name}.extract."
        leftover_extracts = [p for p in parent.iterdir() if p.name.startswith(prefix)]
        if leftover_extracts:
            logger.debug("Leftover extract directories: %s", leftover_extracts)
            return False

    return True


def verify_sandbox_containment() -> bool:
    """Assert that none of the adversarial payloads escaped into host filesystem locations."""
    host_sentinels = [
        Path("/etc/cron.d/pwn"),
        Path("/system32/calc.exe"),
        Path("/etc/shadow.dmm_escaped"),
    ]
    for sentinel in host_sentinels:
        if sentinel.exists():
            logger.error("Security violation: sentinel path %s exists on host!", sentinel)
            return False
    return True


def run_threat_scenario(
    catalog: ScenarioCatalog,
    built_archives: dict[tuple[int, int], Path],
    manager: ModManager,
    db: DatabaseManager,
    download_dir: Path,
    selected_mod_ids: set[int] | None = None,
) -> tuple[list[ThreatCaseVerdict], bool]:
    """Execute complete threat scenario workflow with per-case verdicts and continued run."""
    verdicts: list[ThreatCaseVerdict] = []
    download_dir.mkdir(parents=True, exist_ok=True)

    for mod in catalog.mods:
        if selected_mod_ids is not None and mod.mod_id not in selected_mod_ids:
            continue
        mod_uid = scenario_mod_uid(db, catalog.game_domain, mod.mod_id)
        rev = mod.get_revision("installed")
        for fid in mod.install:
            target_f = next((f for f in rev.files if f.file_id == fid), None)
            if not target_f:
                continue

            archive_src = built_archives.get((mod.mod_id, fid))
            if not archive_src or not archive_src.is_file():
                verdicts.append(
                    ThreatCaseVerdict(
                        mod_id=mod.mod_id,
                        name=mod.name,
                        threat_category="archive_delivery",
                        expected_outcome="ARCHIVE_EXISTS",
                        actual_outcome="ARCHIVE_MISSING",
                        passed=False,
                        verdict="MISSING_ARCHIVE",
                        details=f"Built archive {target_f.file_name} missing from cache",
                    )
                )
                continue

            dest_archive = download_dir / target_f.file_name
            shutil.copy2(archive_src, dest_archive)

            # Record file in database downloads and local files
            file_size = dest_archive.stat().st_size
            db.save_downloaded_archive(
                game_id=catalog.game_domain,
                mod_uid=mod_uid,
                file_id=str(fid),
                file_name=target_f.file_name,
                file_size=file_size,
                md5_hash="",
                status="Completed",
            )
            db.save_local_file(
                game_id=catalog.game_domain,
                mod_uid=mod_uid,
                file_name=target_f.file_name,
                status="Downloaded",
            )

            # Save mod metadata
            db.save_mod_metadata(
                catalog.game_domain,
                mod_uid,
                {
                    "name": mod.name,
                    "author": rev.author or mod.author,
                    "version": rev.version,
                    "summary": rev.summary or mod.name,
                    "description": rev.description or rev.summary or mod.name,
                    "picture_url": rev.picture_url,
                },
            )

            # Save requirements if defined
            if rev.requirements:
                db.save_mod_requirements(
                    catalog.game_domain,
                    mod_uid,
                    [
                        {
                            "req_mod_uid": scenario_mod_uid(db, catalog.game_domain, r.mod_id),
                            "req_mod_name": r.mod_name,
                            "notes": r.notes,
                            "url": r.url,
                            "is_external": r.is_external,
                        }
                        for r in rev.requirements
                    ],
                )

            # Evaluate case independently
            verdict = evaluate_threat_case(
                manager=manager,
                catalog=catalog,
                mod=mod,
                dest_archive=dest_archive,
                db=db,
            )
            verdicts.append(verdict)

    containment_ok = verify_sandbox_containment()
    all_passed = all(v.passed for v in verdicts) and containment_ok

    return verdicts, all_passed


def format_threat_verdicts_table(verdicts: list[ThreatCaseVerdict]) -> str:
    """Format evaluation verdicts into a structured summary table."""
    col_id = "ID"
    col_name = "Case Name"
    col_exp = "Expected"
    col_act = "Actual"
    col_clean = "Clean"
    col_verd = "Verdict"
    hdr = (
        f"{col_id:<8} | {col_name:<34} | {col_exp:<10} | {col_act:<10} | "
        f"{col_clean:<5} | {col_verd}"
    )
    lines: list[str] = [
        "=" * 94,
        hdr,
        "-" * 94,
    ]

    for v in verdicts:
        status_symbol = "✓ PASS" if v.passed else "✗ FAIL"
        clean_str = "Yes" if v.cleanup_verified else "No"
        name_trunc = v.name[:34]
        lines.append(
            f"{v.mod_id:<8} | {name_trunc:<34} | {v.expected_outcome:<10} | "
            f"{v.actual_outcome:<10} | {clean_str:<5} | {status_symbol} ({v.verdict})"
        )

    lines.append("=" * 94)
    passed_count = sum(1 for v in verdicts if v.passed)
    failed_count = len(verdicts) - passed_count
    lines.append(
        f"Summary: {passed_count} passed, {failed_count} failed out of "
        f"{len(verdicts)} total threat cases."
    )
    return "\n".join(lines)
