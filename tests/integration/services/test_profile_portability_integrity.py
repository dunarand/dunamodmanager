"""Integration and regression tests for profile export, import, and identity integrity."""

import io
import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.game_domain import clear_game_domain_cache
from dunamodmanager.core.models.enums import DeployOrderTier, ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import profile_importers, profile_service
from dunamodmanager.core.services.profile_importers import (
    Mo2ProfileImporter,
    ProfileTranslationEngine,
)
from dunamodmanager.core.services.profile_service import (
    ExportConflictError,
    ProfileService,
    capture_export_target_revision,
)
from dunamodmanager.core.utils.mod_url_parser import parse_mod_links


def _make_db(path: Path) -> DatabaseManager:
    db = DatabaseManager(path)
    return db


def _register_provider(
    db: DatabaseManager,
    game_domain: str,
    provider_id: str,
    source: ModSourceType = ModSourceType.NEXUS,
) -> str:
    return db.identities.get_or_create(
        ProviderModReference(game_domain, source, provider_id)
    ).mod_uid


def _seed_installed_package(
    db: DatabaseManager,
    game_domain: str,
    provider_id: str,
    *,
    title: str,
    file_name: str,
    file_id: str,
    status: str = ModStatus.DOWNLOADED,
    md5_hash: str = "d41d8cd98f00b204e9800998ecf8427e",
    file_size: int = 1234,
) -> str:
    uid = _register_provider(db, game_domain, provider_id)
    db.save_mod_metadata(game_domain, uid, {"name": title, "version": "1.0"})
    db.save_local_file(game_domain, uid, file_name, status)
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO downloaded_archives
                (game_id, mod_uid, file_id, file_name, file_size, md5_hash,
                 downloaded_timestamp, status)
            VALUES (?, ?, ?, ?, ?, ?, 1700000000, 'Completed')
            """,
            (game_domain, uid, file_id, file_name, file_size, md5_hash),
        )
    return uid


def test_export_rejects_deleted_profile_and_preserves_destination(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        svc = ProfileService(db)
        out_path = tmp_path / "export.json"
        out_path.write_text('{"keep":"original"}', encoding="utf-8")

        with pytest.raises(ValueError, match="does not exist"):
            svc.export_profile("test_game", "missing_profile", out_path)

        assert out_path.read_text(encoding="utf-8") == '{"keep":"original"}'
    finally:
        db.close()


def test_export_snapshot_prevents_torn_name_and_state_combination(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        uid = _register_provider(db, "test_game", "100")
        db.profiles.create_profile("test_game", "saved", "Saved")
        db.profiles.save_profile_state(
            "test_game",
            "saved",
            [{"mod_uid": uid, "file_name": "payload.zip", "status": ModStatus.ENABLED}],
        )

        # Open a second connection to perform a concurrent committed update
        # while the export snapshot transaction is active.
        writer_conn = sqlite3.connect(str(tmp_path / "db.sqlite"))
        original_get_conn = db.profiles.conn_mgr.get_connection
        mutated = False

        from contextlib import contextmanager

        @contextmanager
        def _interleaved_conn():
            nonlocal mutated
            with original_get_conn() as conn:
                orig_execute = conn.execute

                class _Proxy:
                    def __getattr__(self, name):
                        return getattr(conn, name)

                    def execute(self, sql, *args, **kwargs):
                        nonlocal mutated
                        cur = orig_execute(sql, *args, **kwargs)
                        if not mutated and "FROM mod_profiles WHERE" in sql:
                            mutated = True
                            # Fetch the profile row inside the read snapshot
                            # before the writer commits.
                            row = cur.fetchone()
                            writer_conn.execute(
                                "UPDATE mod_profiles SET name = 'Changed' "
                                "WHERE game_id = 'test_game' AND profile_id = 'saved'"
                            )
                            writer_conn.execute(
                                "UPDATE mod_profile_states SET status = 'Disabled' "
                                "WHERE game_id = 'test_game' AND profile_id = 'saved'"
                            )
                            writer_conn.commit()

                            class _SingleRowCursor:
                                def fetchone(self):
                                    return row

                            return _SingleRowCursor()
                        return cur

                yield _Proxy()

        try:
            db.profiles.conn_mgr.get_connection = _interleaved_conn  # type: ignore[method-assign]
            snap = db.profiles.get_profile_export_snapshot("test_game", "saved")
        finally:
            db.profiles.conn_mgr.get_connection = original_get_conn  # type: ignore[method-assign]
            writer_conn.close()

        assert snap is not None
        assert mutated is True
        # The snapshot must contain one coherent generation (Saved + Enabled).
        assert snap["profile"]["name"] == "Saved"
        assert snap["states"][0]["status"] == ModStatus.ENABLED
    finally:
        db.close()


def test_export_detects_concurrent_external_overwrite_and_creation(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        svc = ProfileService(db)
        uid = _register_provider(db, "test_game", "100")
        db.profiles.create_profile("test_game", "p1", "Saved")
        db.profiles.save_profile_state(
            "test_game",
            "p1",
            [{"mod_uid": uid, "file_name": "payload.zip", "status": ModStatus.ENABLED}],
        )

        # 1. Existing target modified concurrently before exchange_paths
        target = tmp_path / "profile.json"
        target.write_text('{"version":"initial"}', encoding="utf-8")
        initial_rev = capture_export_target_revision(target)
        real_exchange = profile_service.exchange_paths

        def _racy_exchange(a: Path, b: Path) -> None:
            if b == target:
                # Simulate an external save landing just before publication.
                tmp_ext = target.with_name("external.tmp")
                tmp_ext.write_text('{"version":"external_new"}', encoding="utf-8")
                tmp_ext.replace(target)
            real_exchange(a, b)

        monkeypatch.setattr(profile_service, "exchange_paths", _racy_exchange)
        with pytest.raises(ExportConflictError):
            svc.export_profile("test_game", "p1", target, expected_revision=initial_rev)
        assert json.loads(target.read_text(encoding="utf-8")) == {"version": "external_new"}

        # 2. New target created concurrently before rename_without_replacing
        monkeypatch.setattr(profile_service, "exchange_paths", real_exchange)
        new_target = tmp_path / "new_export.json"
        real_noreplace = profile_service.rename_without_replacing

        def _racy_noreplace(src: Path, dst: Path) -> None:
            if dst == new_target:
                new_target.write_text('{"creator":"external"}', encoding="utf-8")
            real_noreplace(src, dst)

        monkeypatch.setattr(profile_service, "rename_without_replacing", _racy_noreplace)
        with pytest.raises(ExportConflictError):
            svc.export_profile("test_game", "p1", new_target)
        assert json.loads(new_target.read_text(encoding="utf-8")) == {"creator": "external"}

        # 3. overwrite=False refuses existing file
        with pytest.raises(ExportConflictError):
            svc.export_profile("test_game", "p1", target, overwrite=False)

        # 4. Confirmed unchanged target exports normally and returns new revision
        fresh_rev = capture_export_target_revision(target)
        published_rev = svc.export_profile("test_game", "p1", target, expected_revision=fresh_rev)
        assert published_rev.exists is True
        assert json.loads(target.read_text(encoding="utf-8"))["profile_name"] == "Saved"
    finally:
        db.close()


def test_export_enforces_importer_item_and_byte_limits_before_replacing(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        svc = ProfileService(db)
        uid = _register_provider(db, "test_game", "100")
        db.profiles.create_profile("test_game", "big", "Big")
        db.profiles.save_profile_state(
            "test_game",
            "big",
            [
                {"mod_uid": uid, "file_name": f"pkg_{i}.zip", "status": ModStatus.DOWNLOADED}
                for i in range(5)
            ],
        )

        target = tmp_path / "export.json"
        target.write_text('{"keep":"safe"}', encoding="utf-8")

        monkeypatch.setattr(profile_service, "MAX_PROFILE_ITEMS", 4)
        monkeypatch.setattr(profile_importers, "MAX_PROFILE_ITEMS", 4)
        with pytest.raises(ValueError, match="too many items"):
            svc.export_profile("test_game", "big", target)
        assert target.read_text(encoding="utf-8") == '{"keep":"safe"}'

        monkeypatch.setattr(profile_service, "MAX_PROFILE_ITEMS", 5)
        monkeypatch.setattr(profile_importers, "MAX_PROFILE_ITEMS", 5)
        monkeypatch.setattr(profile_service, "MAX_PROFILE_INPUT", 120)
        with pytest.raises(ValueError, match="maximum importable size"):
            svc.export_profile("test_game", "big", target)
        assert target.read_text(encoding="utf-8") == '{"keep":"safe"}'

        monkeypatch.setattr(profile_service, "MAX_PROFILE_INPUT", 8 * 1024 * 1024)
        svc.export_profile("test_game", "big", target)
        new_pid, res = svc.import_profile_detailed("test_game", target, local_mods=[])
        assert new_pid
        assert len(res.states) == 5
    finally:
        db.close()


def test_export_reconciles_sparse_active_profile_without_borrowing_for_inactive(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        svc = ProfileService(db)
        db.profiles.create_profile("test_game", "default", "Default")
        db.profiles.set_active_profile("test_game", "default")
        db.profiles.create_profile("test_game", "inactive", "Inactive")

        uid = _seed_installed_package(
            db,
            "test_game",
            "100",
            title="Sample",
            file_name="payload.zip",
            file_id="9",
            status=ModStatus.ENABLED,
        )

        active_path = tmp_path / "active.json"
        inactive_path = tmp_path / "inactive.json"
        svc.export_profile("test_game", "default", active_path)
        svc.export_profile("test_game", "inactive", inactive_path)

        active_data = json.loads(active_path.read_text(encoding="utf-8"))
        inactive_data = json.loads(inactive_path.read_text(encoding="utf-8"))

        assert len(active_data["states"]) == 1
        assert active_data["states"][0]["mod_uid"] == uid
        assert active_data["states"][0]["status"] == ModStatus.ENABLED
        assert active_data["reconciled_from_active_count"] == 1
        assert inactive_data["states"] == []
    finally:
        db.close()


def test_import_retries_profile_id_collision_without_overwriting_existing(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        svc = ProfileService(db)
        uid_prior = _register_provider(db, "test_game", "100")
        db.profiles.create_profile("test_game", "12345678", "Prior")
        db.profiles.save_profile_state(
            "test_game",
            "12345678",
            [{"mod_uid": uid_prior, "file_name": "prior.zip", "status": ModStatus.DISABLED}],
        )

        # File import colliding on first generated ID
        export_file = tmp_path / "saved.json"
        export_file.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "game_domain": "test_game",
                    "profile_name": "Saved",
                    "states": [
                        {
                            "mod_uid": uid_prior,
                            "file_name": "new.zip",
                            "status": ModStatus.ENABLED,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        seq_file = iter(["12345678", "aaaabbbb"])
        monkeypatch.setattr(svc, "_generate_profile_id", lambda: next(seq_file))
        pid_file, res_file = svc.import_profile_detailed("test_game", export_file, local_mods=[])
        assert pid_file == "aaaabbbb"
        assert res_file.profile_name == "Saved"

        # Text import colliding on first generated ID
        seq_text = iter(["12345678", "ccccdddd"])
        monkeypatch.setattr(svc, "_generate_profile_id", lambda: next(seq_text))
        pid_text, res_text = svc.import_profile_from_text(
            "test_game",
            "https://www.nexusmods.com/test_game/mods/200",
            profile_name="Saved",
            local_mods=[],
        )
        assert pid_text == "ccccdddd"
        assert res_text.profile_name == "Saved (1)"

        profiles = {p["profile_id"]: p["name"] for p in svc.get_profiles("test_game")}
        assert profiles["12345678"] == "Prior"
        assert profiles["aaaabbbb"] == "Saved"
        assert profiles["ccccdddd"] == "Saved (1)"
        assert svc.get_profile_states("test_game", "12345678")["prior.zip"]["status"] == (
            ModStatus.DISABLED
        )
    finally:
        db.close()


def test_unresolved_foreign_package_never_projects_or_deploys_same_basename_local_mod(tmp_path):
    db_a = _make_db(tmp_path / "a.sqlite")
    db_b = _make_db(tmp_path / "b.sqlite")
    try:
        # DB A has provider 200 owning payload.zip
        uid_200 = _seed_installed_package(
            db_a,
            "test_game",
            "200",
            title="Foreign Mod",
            file_name="payload.zip",
            file_id="77",
            status=ModStatus.ENABLED,
        )
        db_a.profiles.create_profile("test_game", "src", "Foreign Export")
        db_a.profiles.save_profile_state(
            "test_game",
            "src",
            [{"mod_uid": uid_200, "file_name": "payload.zip", "status": ModStatus.ENABLED}],
        )
        export_path = tmp_path / "foreign.json"
        ProfileService(db_a).export_profile("test_game", "src", export_path)

        # DB B only has provider 100 owning a different payload.zip
        uid_100 = _seed_installed_package(
            db_b,
            "test_game",
            "100",
            title="Local Mod",
            file_name="payload.zip",
            file_id="9",
            status=ModStatus.DOWNLOADED,
        )
        svc_b = ProfileService(db_b)
        db_b.profiles.ensure_default_profile("test_game")
        local_mods = [
            {
                "mod_uid": uid_100,
                "title": "Local Mod",
                "active_file_name": "payload.zip",
                "active_status": ModStatus.DOWNLOADED,
                "source": "nexus",
                "provider_mod_id": "100",
                "files": [
                    {
                        "file_name": "payload.zip",
                        "file_id": "9",
                        "status": ModStatus.DOWNLOADED,
                    }
                ],
            }
        ]
        imported_pid, result = svc_b.import_profile_detailed(
            "test_game", export_path, local_mods=local_mods
        )
        assert result.matched_count == 0
        assert len(result.unmatched_mods) == 1

        saved_rows = db_b.profiles.get_profile_states("test_game", imported_pid)
        assert len(saved_rows) == 1
        assert saved_rows[0]["file_name"].startswith("external:")

        # Projection must NOT mark local provider 100 as Enabled
        projected = svc_b.project_profile_mods("test_game", imported_pid, local_mods)
        assert projected[0]["active_status"] == ModStatus.DOWNLOADED
        assert projected[0]["files"][0]["status"] == ModStatus.DOWNLOADED

        # Preview and activation must NOT enable provider 100
        preview = svc_b.preview_profile_switch("test_game", imported_pid, local_mods=local_mods)
        assert preview["enable_count"] == 0
        assert preview["disable_count"] == 0
        assert preview["unresolved_count"] == 1

        mock_mgr = MagicMock()
        mock_mgr.get_local_mods.return_value = local_mods
        res = svc_b.apply_profile_loadout("test_game", imported_pid, mock_mgr)
        assert res["enabled"] == 0
        mock_mgr.enable_mod.assert_not_called()
    finally:
        db_a.close()
        db_b.close()


def test_cross_database_portable_native_export_resolves_to_local_owner(tmp_path):
    db_a = _make_db(tmp_path / "a.sqlite")
    db_b = _make_db(tmp_path / "b.sqlite")
    try:
        uid_a = _seed_installed_package(
            db_a,
            "test_game",
            "100",
            title="Sample",
            file_name="payload.zip",
            file_id="9",
            md5_hash="abc123",
            file_size=500,
        )
        db_a.profiles.create_profile("test_game", "src", "Portable")
        db_a.profiles.save_profile_state(
            "test_game",
            "src",
            [{"mod_uid": uid_a, "file_name": "payload.zip", "status": ModStatus.ENABLED}],
        )
        export_path = tmp_path / "portable.json"
        ProfileService(db_a).export_profile("test_game", "src", export_path)

        # DB B allocates a different UUID for the same provider & package
        uid_b = _seed_installed_package(
            db_b,
            "test_game",
            "100",
            title="Sample",
            file_name="payload.zip",
            file_id="9",
            md5_hash="abc123",
            file_size=500,
        )
        assert uid_a != uid_b

        svc_b = ProfileService(db_b)
        imported_pid, res = svc_b.import_profile_detailed("test_game", export_path)
        assert res.matched_count == 1
        assert len(res.unmatched_mods) == 0
        rows = db_b.profiles.get_profile_states("test_game", imported_pid)
        assert rows[0]["mod_uid"] == uid_b
        assert rows[0]["file_name"] == "payload.zip"
        assert rows[0]["status"] == ModStatus.ENABLED
        with db_b.get_connection() as conn:
            offsite_count = conn.execute(
                "SELECT COUNT(*) FROM mod_identities WHERE source = 'offsite'"
            ).fetchone()[0]
        assert offsite_count == 0
    finally:
        db_a.close()
        db_b.close()


def test_import_rejects_cross_game_declarations_and_accepts_plugin_aliases(tmp_path, monkeypatch):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        plugin = BaseGamePlugin(
            game_id="test_game",
            domain_name="test_game",
            display_name="Test Display Game",
        )
        monkeypatch.setattr(
            plugin_registry,
            "find_plugin",
            lambda g: plugin if g in ("test_game", "Test Display Game") else None,
        )
        clear_game_domain_cache()
        svc = ProfileService(db)

        payloads = [
            {
                "schema_version": 2,
                "game_domain": "other_game",
                "profile_name": "Wrong",
                "states": [{"file_name": "a.zip", "status": "Enabled"}],
            },
            {
                "gameId": "other_game",
                "name": "Wrong Vortex",
                "modState": {"100": {"enabled": True}},
            },
            {
                "info": {"name": "Wrong Collection", "domainName": "other_game"},
                "mods": [{"name": "Sample", "modId": 100, "fileId": 9}],
            },
        ]
        for idx, payload in enumerate(payloads):
            p = tmp_path / f"wrong_{idx}.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            with pytest.raises(ValueError, match="belongs to game 'other_game'"):
                svc.import_profile_detailed("test_game", p)

        assert svc.get_profiles("test_game") == []
        with db.get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM mod_identities").fetchone()[0] == 0

        # Genuine alias resolves to test_game and succeeds
        alias_file = tmp_path / "alias.json"
        alias_file.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "game_id": "Test Display Game",
                    "profile_name": "Alias OK",
                    "states": [],
                }
            ),
            encoding="utf-8",
        )
        pid, res = svc.import_profile_detailed("test_game", alias_file)
        assert pid
        assert res.profile_name == "Alias OK"
    finally:
        clear_game_domain_cache()
        db.close()


def test_query_form_nexus_file_id_parsing_and_conflict_rejection():
    links = parse_mod_links(
        "https://www.nexusmods.com/test_game/mods/100?tab=files&file_id=10&nmm=1"
    )
    assert len(links) == 1
    assert links[0].provider_mod_id == "100"
    assert links[0].file_id == "10"

    same = parse_mod_links("https://www.nexusmods.com/test_game/mods/100/files/9?file_id=09")
    assert len(same) == 1
    assert same[0].file_id == "9"

    for bad_url in (
        "https://www.nexusmods.com/test_game/mods/100/files/9?file_id=10",
        "https://www.nexusmods.com/test_game/mods/100?file_id=1&file_id=2",
        "https://www.nexusmods.com/test_game/mods/100?file_id=abc",
        "https://www.nexusmods.com/test_game/mods/100?file_id=",
    ):
        with pytest.raises(ValueError, match="file_id"):
            parse_mod_links(bad_url)


def test_confirmation_preview_matches_alternate_version_activation(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        uid = _seed_installed_package(
            db,
            "test_game",
            "100",
            title="Sample",
            file_name="payload.zip",
            file_id="9",
            status=ModStatus.DOWNLOADED,
        )
        db.save_local_file("test_game", uid, "variant.zip", ModStatus.DOWNLOADED)
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO downloaded_archives
                    (game_id, mod_uid, file_id, file_name, file_size, md5_hash,
                     downloaded_timestamp, status)
                VALUES ('test_game', ?, '10', 'variant.zip', 200, 'hash10',
                        1700000001, 'Completed')
                """,
                (uid,),
            )

        local_mods = [
            {
                "mod_uid": uid,
                "title": "Sample",
                "active_file_name": "payload.zip",
                "active_status": ModStatus.DOWNLOADED,
                "source": "nexus",
                "provider_mod_id": "100",
                "files": [
                    {"file_name": "payload.zip", "file_id": "9", "status": ModStatus.DOWNLOADED},
                    {"file_name": "variant.zip", "file_id": "10", "status": ModStatus.DOWNLOADED},
                ],
            }
        ]
        svc = ProfileService(db)
        db.profiles.ensure_default_profile("test_game")
        imported_pid, res = svc.import_profile_from_text(
            "test_game",
            "https://www.nexusmods.com/test_game/mods/100/files/10",
            local_mods=local_mods,
        )
        assert res.matched_count == 1

        preview = svc.preview_profile_switch("test_game", imported_pid, local_mods=local_mods)
        assert preview["enable_count"] == 1
        assert preview["disable_count"] == 0
        assert preview["to_enable"] == [(uid, "Sample", "variant.zip")]
        assert preview["version_changes"] == [(uid, "Sample", "payload.zip", "variant.zip")]
    finally:
        db.close()


def test_duplicate_import_decisions_coalesce_identical_and_reject_conflicts(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        uid = _seed_installed_package(
            db,
            "test_game",
            "100",
            title="Sample",
            file_name="payload.zip",
            file_id="9",
        )
        svc = ProfileService(db)

        # Parent link + exact link resolving to the single installed package coalesce to 1
        pid, res = svc.import_profile_from_text(
            "test_game",
            "\n".join(
                [
                    "https://www.nexusmods.com/test_game/mods/100",
                    "https://www.nexusmods.com/test_game/mods/100/files/9",
                ]
            ),
        )
        assert res.matched_count == 1
        assert len(res.states) == 1
        assert len(db.profiles.get_profile_states("test_game", pid)) == 1

        # Conflicting statuses reject atomically regardless of input order
        for order in (
            [ModStatus.ENABLED.value, ModStatus.DISABLED.value],
            [ModStatus.DISABLED.value, ModStatus.ENABLED.value],
        ):
            conflict_file = tmp_path / f"conflict_{order[0]}.json"
            conflict_file.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "game_domain": "test_game",
                        "profile_name": "Conflict",
                        "states": [
                            {"mod_uid": uid, "file_name": "payload.zip", "status": order[0]},
                            {"mod_uid": uid, "file_name": "payload.zip", "status": order[1]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            before = len(svc.get_profiles("test_game"))
            with pytest.raises(ValueError, match="Conflicting duplicate"):
                svc.import_profile_detailed("test_game", conflict_file)
            assert len(svc.get_profiles("test_game")) == before
    finally:
        db.close()


def test_strict_structured_input_validation_rejects_malformed_payloads(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        svc = ProfileService(db)
        bad_payloads = [
            {
                "schema_version": 77,
                "states": [{"file_name": "a.zip", "status": "Enabled"}],
            },
            {
                "schema_version": 2,
                "states": [None, {}, "bad"],
            },
            {
                "schema_version": 2,
                "states": [{"file_name": "a.zip", "status": "Enabled"}, {}],
            },
            {
                "id": "v1",
                "name": "Bad Bool Vortex",
                "modState": {"100": {"enabled": "false"}},
            },
            {
                "info": {"name": "Bad Optional Collection"},
                "mods": [{"name": "Sample", "modId": 100, "optional": "false"}],
            },
        ]
        for idx, payload in enumerate(bad_payloads):
            p = tmp_path / f"bad_{idx}.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            with pytest.raises(ValueError):
                svc.import_profile_detailed("test_game", p, local_mods=[])

        assert svc.get_profiles("test_game") == []

        # Intentional empty native export is accepted
        empty_path = tmp_path / "empty.json"
        empty_path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "game_domain": "test_game",
                    "profile_name": "Empty",
                    "states": [],
                }
            ),
            encoding="utf-8",
        )
        pid, res = svc.import_profile_detailed("test_game", empty_path, local_mods=[])
        assert pid
        assert res.total_items == 0
    finally:
        db.close()


def test_mo2_zip_metadata_binding_is_unambiguous_and_order_independent():
    def _build_zip(entries: list[tuple[str, str]]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in entries:
                zf.writestr(name, content)
        return buf.getvalue()

    entries = [
        ("first/modlist.txt", "+Sample\n"),
        ("first/Sample/meta.ini", "[General]\nmodid=999\nversion=1.0\n"),
        ("second/Sample/meta.ini", "[General]\nmodid=100\nversion=2.0\n"),
    ]
    _, items_fwd = Mo2ProfileImporter.parse_zip(_build_zip(entries))
    _, items_rev = Mo2ProfileImporter.parse_zip(_build_zip(list(reversed(entries))))
    assert items_fwd[0].provider_mod_id == "999"
    assert items_rev[0].provider_mod_id == "999"

    malformed = _build_zip(
        [
            ("modlist.txt", "+Sample\n"),
            ("mods/Sample/meta.ini", "[General]\nmodid=999\nINVALID LINE WITHOUT EQUALS\n"),
        ]
    )
    with pytest.raises(ValueError, match="Failed to parse MO2 metadata"):
        Mo2ProfileImporter.parse_zip(malformed)

    multi_list = _build_zip(
        [
            ("a/modlist.txt", "+Sample\n"),
            ("b/modlist.txt", "-Sample\n"),
        ]
    )
    with pytest.raises(ValueError, match="multiple MO2 'modlist.txt'"):
        Mo2ProfileImporter.parse_zip(multi_list)


def test_text_detection_ignores_comments_and_rejects_mixed_or_empty_inputs():
    res_commented = ProfileTranslationEngine.parse_text(
        "# header comment 1\n# header comment 2\n+Sample\n",
        "test_game",
        [],
    )
    assert res_commented.source_format == "mo2_modlist"
    assert len(res_commented.states) == 1

    for bad_text in (
        "+Sample\nhttps://www.nexusmods.com/test_game/mods/222\n",
        "# only comment\n",
        "*Separator Only\n",
        "just arbitrary prose with no mod entries\n",
        "https://www.nexusmods.com/other_game/mods/99\n",
    ):
        with pytest.raises(ValueError):
            ProfileTranslationEngine.parse_text(bad_text, "test_game", [])

    res_mixed_games = ProfileTranslationEngine.parse_text(
        "https://www.nexusmods.com/test_game/mods/100\n"
        "https://www.nexusmods.com/other_game/mods/200\n",
        "test_game",
        [],
    )
    assert len(res_mixed_games.states) == 1
    assert len(res_mixed_games.unconsumed_lines) == 1
    assert res_mixed_games.warnings


def test_native_v2_round_trips_orders_plugin_orders_overwrites_and_recipes(tmp_path):
    db_a = _make_db(tmp_path / "a.sqlite")
    db_b = _make_db(tmp_path / "b.sqlite")
    try:
        uid_a1 = _seed_installed_package(
            db_a, "test_game", "100", title="First", file_name="first.zip", file_id="1"
        )
        uid_a2 = _seed_installed_package(
            db_a, "test_game", "101", title="Second", file_name="second.zip", file_id="2"
        )
        svc_a = ProfileService(db_a)
        db_a.profiles.create_profile("test_game", "src", "Full Build")
        db_a.profiles.save_profile_state(
            "test_game",
            "src",
            [
                {"mod_uid": uid_a1, "file_name": "first.zip", "status": ModStatus.ENABLED},
                {"mod_uid": uid_a2, "file_name": "second.zip", "status": ModStatus.DISABLED},
            ],
        )
        db_a.deploy_order.set_batch_mod_orders(
            "test_game",
            "src",
            [
                (uid_a1, DeployOrderTier.HEAD, 1, 100),
                (uid_a2, DeployOrderTier.TAIL, 2, 9020),
            ],
        )
        db_a.deploy_order.set_plugin_load_orders(
            "test_game",
            "src",
            [
                ("Base.esm", 0, 1, None, "HEAD"),
                ("First.esp", 10, 1, uid_a1, "BODY"),
            ],
        )
        db_a.overwrites.set_mod_overwrite(
            "test_game",
            "src",
            uid_a1,
            uid_a2,
            dominant_component="comp_a",
            subordinate_component="comp_b",
        )
        db_a.recipes.save_recipe(
            StagingRecipe(
                game_id="test_game",
                mod_uid=uid_a1,
                profile_id="src",
                recipe_type=RecipeType.FILE_FILTER,
                excluded_patterns=["*.bak"],
            )
        )

        export_path = tmp_path / "full.json"
        svc_a.export_profile("test_game", "src", export_path)

        # Round-trip into an independent DB with distinct UUIDs for the same providers
        uid_b1 = _seed_installed_package(
            db_b, "test_game", "100", title="First", file_name="first.zip", file_id="1"
        )
        uid_b2 = _seed_installed_package(
            db_b, "test_game", "101", title="Second", file_name="second.zip", file_id="2"
        )
        svc_b = ProfileService(db_b)
        imp_pid, res = svc_b.import_profile_detailed("test_game", export_path)
        assert res.matched_count == 2

        orders = {
            str(r["mod_uid"]): (str(r["tier"]), int(r["tier_index"]), int(r["order_index"]))
            for r in db_b.deploy_order.get_ordered_mods("test_game", imp_pid)
        }
        assert orders == {
            uid_b1: (DeployOrderTier.HEAD, 1, 100),
            uid_b2: (DeployOrderTier.TAIL, 2, 9020),
        }

        plugins = [
            (str(r["plugin_name"]), int(r["load_index"]), int(r["enabled"]), r["mod_uid"])
            for r in db_b.deploy_order.get_plugin_load_orders("test_game", imp_pid)
        ]
        assert plugins == [
            ("Base.esm", 0, 1, None),
            ("First.esp", 10, 1, uid_b1),
        ]

        ow = db_b.overwrites.get_mod_overwrites("test_game", imp_pid)
        assert len(ow) == 1
        assert str(ow[0]["dominant_mod_uid"]) == uid_b1
        assert str(ow[0]["subordinate_mod_uid"]) == uid_b2
        assert str(ow[0]["dominant_component"]) == "comp_a"
        assert str(ow[0]["subordinate_component"]) == "comp_b"

        rec = db_b.recipes.get_recipe("test_game", uid_b1, profile_id=imp_pid)
        assert rec is not None
        assert rec.excluded_patterns == ["*.bak"]
    finally:
        db_a.close()
        db_b.close()


def test_later_exact_installation_re_resolves_unresolved_reference(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        svc = ProfileService(db)
        db.profiles.ensure_default_profile("test_game")
        imported_pid, res = svc.import_profile_from_text(
            "test_game",
            "https://www.nexusmods.com/test_game/mods/222/files/9",
            local_mods=[],
        )
        assert res.matched_count == 0
        assert db.profiles.get_profile_states("test_game", imported_pid)[0]["file_name"].startswith(
            "external:"
        )

        # Install the exact package later
        uid_222 = _seed_installed_package(
            db,
            "test_game",
            "222",
            title="Later Mod",
            file_name="another.zip",
            file_id="9",
            status=ModStatus.DOWNLOADED,
        )
        local_mods = [
            {
                "mod_uid": uid_222,
                "title": "Later Mod",
                "active_file_name": "another.zip",
                "active_status": ModStatus.DOWNLOADED,
                "source": "nexus",
                "provider_mod_id": "222",
                "files": [
                    {"file_name": "another.zip", "file_id": "9", "status": ModStatus.DOWNLOADED}
                ],
            }
        ]
        projected = svc.project_profile_mods("test_game", imported_pid, local_mods)
        assert projected[0]["active_status"] == ModStatus.ENABLED
        preview = svc.preview_profile_switch("test_game", imported_pid, local_mods=local_mods)
        assert preview["enable_count"] == 1
        assert preview["unresolved_count"] == 0
        assert preview["to_enable"] == [(uid_222, "Later Mod", "another.zip")]

        # Ambiguous parent-only link with two files remains unresolved
        ambig_pid, _ = svc.import_profile_from_text(
            "test_game",
            "https://www.nexusmods.com/test_game/mods/222",
            local_mods=[],
        )
        db.save_local_file("test_game", uid_222, "second.zip", ModStatus.DOWNLOADED)
        local_mods[0]["files"].append(
            {"file_name": "second.zip", "file_id": "10", "status": ModStatus.DOWNLOADED}
        )
        ambig_preview = svc.preview_profile_switch("test_game", ambig_pid, local_mods=local_mods)
        assert ambig_preview["enable_count"] == 0
        assert ambig_preview["unresolved_count"] == 1
    finally:
        db.close()


def test_direct_text_import_without_local_mods_uses_component_candidates(tmp_path):
    db = _make_db(tmp_path / "db.sqlite")
    try:
        uid = _seed_installed_package(
            db,
            "test_game",
            "100",
            title="Sample",
            file_name="payload.zip",
            file_id="9",
        )
        svc = ProfileService(db)
        pid, res = svc.import_profile_from_text(
            "test_game", "https://www.nexusmods.com/test_game/mods/100"
        )
        rows = db.profiles.get_profile_states("test_game", pid)
        assert res.matched_count == 1
        assert len(rows) == 1
        assert rows[0]["mod_uid"] == uid
        assert rows[0]["file_name"] == "payload.zip"
    finally:
        db.close()
