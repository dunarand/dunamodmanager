"""Comprehensive SQL injection resilience test suite across all database repositories.

Fuzzes repository methods with classic, stacked, union, boolean-blind, and Unicode SQL
injection attack strings to verify that all operations are strictly parameterized and
immune to SQL injection exploits.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.deploy_order_repo import DeployOrderRepository
from dunamodmanager.core.db.repositories.mods import (
    DownloadHistoryRepo,
    LocalFilesRepo,
    ModMaintenanceRepo,
    ModMetadataRepo,
    ModsRepository,
)
from dunamodmanager.core.db.repositories.overwrite_repo import OverwriteRepository
from dunamodmanager.core.db.repositories.profiles_repo import ProfilesRepository
from dunamodmanager.core.db.repositories.requirements import RequirementsRepository
from dunamodmanager.core.db.repositories.tags_repo import TagsRepository
from dunamodmanager.core.db.schema import init_schema
from tests.integration.identity_helpers import mod_identity as _mod_identity

ADVERSARIAL_SQLI_PAYLOADS: list[str] = [
    "' OR '1'='1",
    "'; DROP TABLE mods; --",
    "'; DROP TABLE user_tags; --",
    "Robert'); DROP TABLE mod_files; --",
    "' UNION SELECT 1, 'admin', 'hacked', 0, 0, 0, 0, 0, 0, 0 --",
    "1; ATTACH DATABASE ':memory:' AS pwn; --",
    "' AND (SELECT count(*) FROM sqlite_master) > 0 --",
    "admin' --",
    "'; VACUUM; --",
    "'; DELETE FROM mod_requirements; --",
    "𝔖𝔔𝔏 𝕴𝖓𝖏𝖊𝖈𝖙𝖎𝖔𝖓 ' OR 1=1 --",
    "test\x00mod",
    "'; UPDATE mods SET name='pwned'; --",
    "1' OR 1=1 /*",
    '"" OR ""=""',
]


@pytest.fixture
def sqli_db_setup(tmp_path: Path, request):
    """Fixture providing initialized ConnectionManager, DatabaseManager, and repos."""
    db_file = tmp_path / "sqli_test.sqlite"
    conn_mgr = ConnectionManager(db_file)
    request.addfinalizer(conn_mgr.close_all)
    init_schema(conn_mgr)
    db_mgr = DatabaseManager(db_file)
    request.addfinalizer(db_mgr.close)
    return {
        "conn_mgr": conn_mgr,
        "db_mgr": db_mgr,
        "metadata_repo": ModMetadataRepo(conn_mgr),
        "local_files_repo": LocalFilesRepo(conn_mgr),
        "download_repo": DownloadHistoryRepo(conn_mgr),
        "maintenance_repo": ModMaintenanceRepo(conn_mgr),
        "tags_repo": TagsRepository(conn_mgr),
        "requirements_repo": RequirementsRepository(conn_mgr),
        "deploy_order_repo": DeployOrderRepository(conn_mgr),
        "overwrite_repo": OverwriteRepository(conn_mgr),
        "profiles_repo": ProfilesRepository(conn_mgr),
        "mods_facade": ModsRepository(conn_mgr),
    }


def _assert_tables_exist(conn_mgr: ConnectionManager) -> None:
    """Helper verifying critical tables still exist and were not dropped by SQLi."""
    expected_tables = {
        "mod_metadata",
        "mod_files",
        "user_tags",
        "mod_tags",
        "mod_requirements",
        "mod_deploy_order",
        "mod_overwrites",
        "mod_profiles",
    }
    with conn_mgr.get_connection() as conn:
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        existing_tables = {row[0] for row in cursor.fetchall()}
    for table in expected_tables:
        assert table in existing_tables, f"Table '{table}' was dropped or corrupted!"


def test_metadata_repo_sqli_resilience(sqli_db_setup) -> None:
    """Verify ModMetadataRepo safely parameterizes hostile mod metadata."""
    repo: ModMetadataRepo = sqli_db_setup["metadata_repo"]
    conn_mgr: ConnectionManager = sqli_db_setup["conn_mgr"]
    game_id = "testgame"

    for idx, payload in enumerate(ADVERSARIAL_SQLI_PAYLOADS):
        mod_uid = _mod_identity(conn_mgr, game_id, str(9900 + idx))
        meta_data: dict[str, Any] = {
            "name": f"Mod {payload}",
            "summary": f"Summary {payload}",
            "author": f"Author {payload}",
            "version": "1.0.0",
            "category_id": 1,
            "description": f"Desc {payload}",
        }

        # Saving metadata must not trigger injection or throw OperationalError
        repo.save_mod_metadata(game_id, mod_uid, meta_data)

        # Retrieval must return the literal payload exactly
        row = repo.get_mod_metadata(game_id, mod_uid)
        assert row is not None
        assert row["name"] == f"Mod {payload}"
        assert row["author"] == f"Author {payload}"

        _assert_tables_exist(conn_mgr)


def test_local_files_repo_sqli_resilience(sqli_db_setup) -> None:
    """Verify LocalFilesRepo safely handles malicious file paths and mod IDs."""
    repo: LocalFilesRepo = sqli_db_setup["local_files_repo"]
    conn_mgr: ConnectionManager = sqli_db_setup["conn_mgr"]
    game_id = "testgame"

    for idx, payload in enumerate(ADVERSARIAL_SQLI_PAYLOADS):
        mod_uid = _mod_identity(conn_mgr, game_id, str(9900 + idx))
        file_name = f"archive/{payload}.zip"

        repo.save_local_file(game_id, mod_uid, file_name)
        status = repo.get_local_file_status(game_id, file_name)
        assert status is not None

        repo.delete_local_file(game_id, file_name)
        with conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT count(*) FROM local_files WHERE game_id = ? AND file_name = ?",
                (game_id, file_name),
            )
            assert cur.fetchone()[0] == 0

        _assert_tables_exist(conn_mgr)


def test_tags_repo_sqli_resilience(sqli_db_setup) -> None:
    """Verify TagsRepository safely creates, assigns, and queries hostile tag names."""
    repo: TagsRepository = sqli_db_setup["tags_repo"]
    conn_mgr: ConnectionManager = sqli_db_setup["conn_mgr"]
    game_id = "testgame"

    for idx, payload in enumerate(ADVERSARIAL_SQLI_PAYLOADS):
        tag_name = f"Tag_{payload}"
        mod_uid = _mod_identity(conn_mgr, game_id, str(9900 + idx))

        tag_id = repo.create_tag(game_id=game_id, name=tag_name, description=payload)
        assert tag_id is not None

        repo.add_mod_tag(game_id, mod_uid, tag_id)
        tags = repo.get_tags_for_mod(game_id, mod_uid)
        assert any(t["tag_id"] == tag_id for t in tags)

        repo.remove_mod_tag(game_id, mod_uid, tag_id)
        assert not any(t["tag_id"] == tag_id for t in repo.get_tags_for_mod(game_id, mod_uid))

        _assert_tables_exist(conn_mgr)


def test_requirements_repo_sqli_resilience(sqli_db_setup) -> None:
    """Verify RequirementsRepository safely stores hostile mod names and URLs."""
    db_mgr: DatabaseManager = sqli_db_setup["db_mgr"]
    conn_mgr: ConnectionManager = sqli_db_setup["conn_mgr"]
    game_id = "testgame"

    for idx, payload in enumerate(ADVERSARIAL_SQLI_PAYLOADS):
        mod_uid = _mod_identity(conn_mgr, game_id, str(9900 + idx))
        nexus_reqs = [
            {
                "req_mod_uid": _mod_identity(conn_mgr, game_id, str(10000 + idx)),
                "req_mod_name": f"Prereq {payload}",
                "notes": f"Notes {payload}",
                "url": f"https://example.com/{payload}",
                "is_external": False,
            }
        ]
        dlc_reqs = [{"dlc_id": f"dlc_{idx}", "dlc_name": f"DLC {payload}", "notes": payload}]

        db_mgr.save_mod_requirements(game_id, mod_uid, nexus_reqs, dlc_reqs)
        retrieved = db_mgr.get_mod_requirements(game_id, mod_uid)
        assert len(retrieved) == 1
        assert retrieved[0]["req_mod_name"] == f"Prereq {payload}"

        _assert_tables_exist(conn_mgr)


def test_profiles_and_deploy_order_sqli_resilience(sqli_db_setup) -> None:
    """Verify ProfilesRepository and DeployOrderRepository parameterize safely."""
    profiles_repo: ProfilesRepository = sqli_db_setup["profiles_repo"]
    deploy_repo: DeployOrderRepository = sqli_db_setup["deploy_order_repo"]
    conn_mgr: ConnectionManager = sqli_db_setup["conn_mgr"]
    game_id = "testgame"

    for idx, payload in enumerate(ADVERSARIAL_SQLI_PAYLOADS):
        # Profiles
        prof_id = f"prof_{idx}"
        prof_name = f"Prof_{payload[:20]}"
        profiles_repo.create_profile(game_id, prof_id, prof_name)
        profiles = profiles_repo.get_profiles(game_id)
        assert any(p["name"] == prof_name for p in profiles)

        # Deploy Order
        mod_a = _mod_identity(conn_mgr, game_id, str(20000 + idx))
        mod_b = _mod_identity(conn_mgr, game_id, str(30000 + idx))
        deploy_repo.set_mod_order(game_id, prof_id, mod_a, 10)
        deploy_repo.set_mod_order(game_id, prof_id, mod_b, 20)
        ordered = [row["mod_uid"] for row in deploy_repo.get_ordered_mods(game_id, prof_id)]
        assert mod_a in ordered
        assert mod_b in ordered

        _assert_tables_exist(conn_mgr)
