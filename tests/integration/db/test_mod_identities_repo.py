"""Permanent identities survive imports, association changes, and storage failures."""

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from uuid import UUID, uuid4

import pytest

from dunamodmanager.core.db import (
    ConnectionManager,
    DatabaseManager,
    ModIdentitiesRepository,
    ModIdentityConflictError,
)
from dunamodmanager.core.db.schema import init_schema
from dunamodmanager.core.models import ModIdentity, ModSourceType, ProviderModReference
from tests.integration.identity_helpers import local_mod_identity


def test_reimports_reuse_identity_without_remote_metadata(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    assert db.identities.get_by_provider(reference) is None

    first = db.identities.get_or_create(reference)
    second = db.identities.get_or_create(reference)

    assert UUID(first.mod_uid).version == 4
    assert second == first
    assert db.identities.get(first.mod_uid) == first
    assert db.identities.get(UUID(first.mod_uid).hex) == first
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_identities").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM mod_metadata").fetchone()[0] == 0


def test_identity_survives_reopening_and_schema_initialization(
    isolated_db: DatabaseManager, request
) -> None:
    db = isolated_db
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    identity = db.identities.get_or_create(reference)

    connection_mgr = ConnectionManager(db.db_path)
    request.addfinalizer(connection_mgr.close_all)
    init_schema(connection_mgr)
    reopened = ModIdentitiesRepository(connection_mgr)

    assert reopened.get_or_create(reference) == identity
    with connection_mgr.get_connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_equivalent_nexus_ids_reuse_the_same_identity(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    equivalent_reference = ProviderModReference(" TEST_GAME ", ModSourceType.NEXUS, " 00100 ")

    assert db.identities.get_or_create(equivalent_reference) == identity
    assert db.identities.get_by_provider(equivalent_reference) == identity


def test_identical_upstream_ids_in_different_games_are_isolated(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    first_reference = ProviderModReference("test_game_a", ModSourceType.NEXUS, "100")
    second_reference = ProviderModReference("test_game_b", ModSourceType.NEXUS, "100")

    first = db.identities.get_or_create(first_reference)
    second = db.identities.get_or_create(second_reference)

    assert first.mod_uid != second.mod_uid
    assert db.identities.get_by_provider(first_reference) == first
    assert db.identities.get_by_provider(second_reference) == second


def test_identical_upstream_ids_from_different_sources_are_isolated(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    first_reference = ProviderModReference("test_game", ModSourceType.GITHUB, "owner/package")
    second_reference = ProviderModReference(
        "test_game", ModSourceType.THUNDERSTORE, "owner/package"
    )

    first = db.identities.get_or_create(first_reference)
    second = db.identities.get_or_create(second_reference)

    assert first.mod_uid != second.mod_uid
    assert db.identities.get_by_provider(first_reference) == first
    assert db.identities.get_by_provider(second_reference) == second


@pytest.mark.parametrize("source", [ModSourceType.GITHUB, ModSourceType.THUNDERSTORE])
def test_provider_lookup_preserves_names_and_ignores_case(
    isolated_db: DatabaseManager, source: ModSourceType
) -> None:
    db = isolated_db
    reference = ProviderModReference("TEST_GAME", source, "Owner_Name/Package.Name")
    identity = db.identities.get_or_create(reference)
    alternate = ProviderModReference("test_game", source, "owner_name/package.name")

    assert db.identities.get_or_create(alternate) == identity
    assert db.identities.get_by_provider(alternate) == identity
    assert identity.provider_mod_id == reference.provider_mod_id


def test_provider_names_are_not_truncated_or_sanitized_into_one_identity(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    shared_prefix = "a" * 80
    references = [
        ProviderModReference("test_game", ModSourceType.GITHUB, f"owner/{shared_prefix}a"),
        ProviderModReference("test_game", ModSourceType.GITHUB, f"owner/{shared_prefix}b"),
        ProviderModReference("test_game", ModSourceType.GITHUB, "owner/package-name"),
        ProviderModReference("test_game", ModSourceType.GITHUB, "owner/package_name"),
    ]
    identities = [db.identities.get_or_create(reference) for reference in references]

    assert len({identity.mod_uid for identity in identities}) == len(references)
    for reference, identity in zip(references, identities, strict=True):
        assert db.identities.get_by_provider(reference) == identity
        assert identity.provider_mod_id == reference.provider_mod_id


def test_offsite_references_have_distinct_permanent_ids_without_provider_metadata(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    first = db.identities.get_or_create_offsite_reference("test_game", "reference_one")
    second = db.identities.get_or_create_offsite_reference("test_game", "reference_two")

    assert first.mod_uid != second.mod_uid
    assert first.source == second.source == ModSourceType.OFFSITE
    assert first.provider_mod_id is second.provider_mod_id is None
    assert db.identities.get(first.mod_uid) == first
    assert db.identities.get(second.mod_uid) == second


def test_local_mod_association_preserves_uuid_and_prevents_duplicate_import(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    local = local_mod_identity(db, "test_game")
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")

    associated = db.identities.set_provider(local.mod_uid, reference)

    assert associated.mod_uid == local.mod_uid
    assert associated.source == reference.source
    assert associated.provider_mod_id == reference.provider_mod_id
    assert db.identities.get_or_create(reference) == associated


def test_correcting_provider_or_game_preserves_uuid(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    original_reference = ProviderModReference("test_game_a", ModSourceType.NEXUS, "100")
    original = db.identities.get_or_create(original_reference)
    corrected_reference = ProviderModReference("test_game_b", ModSourceType.GITHUB, "owner/package")

    corrected = db.identities.set_provider(original.mod_uid, corrected_reference)

    assert corrected.mod_uid == original.mod_uid
    assert db.identities.get_by_provider(original_reference) is None
    assert db.identities.get_or_create(corrected_reference) == corrected


def test_association_collision_preserves_both_identities(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    upstream = db.identities.get_or_create(reference)
    local = local_mod_identity(db, "test_game")

    with pytest.raises(ModIdentityConflictError):
        db.identities.set_provider(local.mod_uid, reference)

    assert db.identities.get(local.mod_uid) == local
    assert db.identities.get_by_provider(reference) == upstream
    assert db.identities.get_or_create(reference) == upstream


def test_missing_identity_cannot_be_associated_or_implicitly_created(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    mod_uid = str(uuid4())
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")

    assert db.identities.get(mod_uid) is None
    with pytest.raises(KeyError):
        db.identities.set_provider(mod_uid, reference)
    assert db.identities.get(mod_uid) is None
    assert db.identities.get_by_provider(reference) is None


def test_concurrent_imports_allocate_one_identity(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    barrier = Barrier(6)

    def import_mod() -> ModIdentity:
        connection = ConnectionManager(db.db_path)
        try:
            barrier.wait(timeout=10)
            return ModIdentitiesRepository(connection).get_or_create(reference)
        finally:
            connection.close_all()

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(lambda _: import_mod(), range(6)))

    assert len({identity.mod_uid for identity in results}) == 1
    assert db.identities.get_by_provider(reference) == results[0]
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_identities").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("source", "provider_mod_id"),
    [("unknown", "100"), ("nexus", None), ("nexus", ""), ("offsite", "100")],
)
def test_database_rejects_inconsistent_identity_records(
    isolated_db: DatabaseManager, source: str, provider_mod_id: str | None
) -> None:
    db = isolated_db
    with pytest.raises(sqlite3.IntegrityError), db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id)
            VALUES (?, 'test_game', ?, ?)
            """,
            (str(uuid4()), source, provider_mod_id),
        )
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_identities").fetchone()[0] == 0


def test_database_enforces_case_insensitive_upstream_uniqueness(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    reference = ProviderModReference("test_game", ModSourceType.THUNDERSTORE, "Team/Package")
    original = db.identities.get_or_create(reference)

    with pytest.raises(sqlite3.IntegrityError), db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id)
            VALUES (?, ?, ?, ?)
            """,
            (str(uuid4()), reference.game_domain, reference.source, "team/package"),
        )

    assert db.identities.get_by_provider(reference) == original


def test_uuid_collision_is_not_treated_as_an_existing_upstream_mod(
    isolated_db: DatabaseManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = isolated_db
    local = local_mod_identity(db, "test_game")
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    monkeypatch.setattr(
        "dunamodmanager.core.db.repositories.mod_identities_repo.uuid4", lambda: UUID(local.mod_uid)
    )

    with pytest.raises(sqlite3.IntegrityError):
        db.identities.get_or_create(reference)

    assert db.identities.get(local.mod_uid) == local
    assert db.identities.get_by_provider(reference) is None


def test_unrelated_integrity_failures_propagate_without_changing_identity(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    local = local_mod_identity(db, "test_game")
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    with db.get_connection() as conn:
        conn.execute(
            """
            CREATE TRIGGER reject_association BEFORE UPDATE ON mod_identities
            BEGIN SELECT RAISE(ABORT, 'rejected association'); END
            """
        )

    with pytest.raises(sqlite3.IntegrityError) as failure:
        db.identities.set_provider(local.mod_uid, reference)

    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER
    assert db.identities.get(local.mod_uid) == local
    assert db.identities.get_by_provider(reference) is None


def test_readonly_database_failure_is_not_treated_as_success(
    isolated_db: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    db = isolated_db
    local = local_mod_identity(db, "test_game")
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    connection_mgr = ConnectionManager(db.db_path)
    request.addfinalizer(connection_mgr.close_all)

    @contextmanager
    def readonly_connection() -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(f"{db.db_path.as_uri()}?mode=ro", uri=True)
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr(connection_mgr, "get_connection", readonly_connection)
    repository = ModIdentitiesRepository(connection_mgr)

    with pytest.raises(sqlite3.OperationalError) as failure:
        repository.get_or_create(reference)

    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
    assert db.identities.get(local.mod_uid) == local
    assert db.identities.get_by_provider(reference) is None


def test_full_database_rolls_back_identity_allocation(
    isolated_db: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    db = isolated_db
    local = local_mod_identity(db, "test_game")
    reference = ProviderModReference("test_game", ModSourceType.GITHUB, "owner/" + "a" * 32768)
    connection_mgr = ConnectionManager(db.db_path)
    request.addfinalizer(connection_mgr.close_all)
    get_connection = connection_mgr.get_connection

    @contextmanager
    def full_connection() -> Iterator[sqlite3.Connection]:
        with get_connection() as conn:
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            conn.execute(f"PRAGMA max_page_count = {page_count}")
            yield conn

    monkeypatch.setattr(connection_mgr, "get_connection", full_connection)
    repository = ModIdentitiesRepository(connection_mgr)

    with pytest.raises(sqlite3.OperationalError) as failure:
        repository.get_or_create(reference)

    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert db.identities.get(local.mod_uid) == local
    assert db.identities.get_by_provider(reference) is None
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_identities").fetchone()[0] == 1
