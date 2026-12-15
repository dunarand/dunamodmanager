"""End-to-End integration tests for Deploy Order / Load Order subsystem.

Validates:
1. Multi-profile load order isolation.
2. Profile activation relinking of conflicting asset symlinks.
3. Lexicographical resolution (first_wins vs last_wins) conflict winning under engine rules.
4. Pristine preservation of staged mod files.
"""

from pathlib import Path

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins import BaseGamePlugin, DeployOrderConfig, plugin_registry


def _create_mock_prefix_plugin(deployment_root: Path, rule: str = "first_wins") -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=deployment_root,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule=rule,
            target_patterns=["archive/pc/mod/*.archive", "archive/pc/mod/*.xl"],
            prefix_format="{index:04d}_",
            step_size=10,
            conflicting_order_files=["archive/pc/mod/modlist.txt"],
        ),
    )


@pytest.mark.parametrize("order_rule", ["first_wins", "last_wins"])
def test_deploy_order_e2e_profile_switching_and_conflict_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order_rule: str,
    request,
) -> None:
    """Validate profile switching and conflict resolution under first_wins and last_wins."""
    # 1. Environment & Paths Setup
    staging_root = tmp_path / "staging" / "Test Game"
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "test.sqlite"

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)

    game_domain = "test_game"
    plugin = _create_mock_prefix_plugin(deployment_root, rule=order_rule)
    plugin_registry.register(plugin)

    # 2. ModManager & DB initialization
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    parent_1 = _mod_identity(manager.db, "test_game", "100")
    parent_2 = _mod_identity(manager.db, "test_game", "101")

    # 3. Create Staged Mods with conflicting files
    # Mod A (Textures A)
    moda_dir = staging_root / f"ModA_{parent_1}"
    moda_dir.mkdir(parents=True, exist_ok=True)
    moda_file = moda_dir / "archive" / "pc" / "mod" / "texture_overhaul.archive"
    moda_file.parent.mkdir(parents=True, exist_ok=True)
    moda_file.write_text("TEXTURE_CONTENT_A", encoding="utf-8")
    (moda_dir / ".dmm_staged").write_text("modA.zip", encoding="utf-8")

    # Mod B (Textures B)
    modb_dir = staging_root / f"ModB_{parent_2}"
    modb_dir.mkdir(parents=True, exist_ok=True)
    modb_file = modb_dir / "archive" / "pc" / "mod" / "texture_overhaul.archive"
    modb_file.parent.mkdir(parents=True, exist_ok=True)
    modb_file.write_text("TEXTURE_CONTENT_B", encoding="utf-8")
    (modb_dir / ".dmm_staged").write_text("modB.zip", encoding="utf-8")

    # Save to DB as installed/enabled
    manager.db.save_local_file(game_domain, parent_1, "modA.zip", status=ModStatus.ENABLED)
    manager.db.save_local_file(game_domain, parent_2, "modB.zip", status=ModStatus.ENABLED)

    # 4. Create Two Distinct Profiles
    # Profile "alpha": Mod A = 10, Mod B = 20
    manager.db.profiles.create_profile(game_domain, "alpha", "Profile Alpha")
    manager.set_mod_deploy_order(game_domain, parent_1, 10, profile_id="alpha")
    manager.set_mod_deploy_order(game_domain, parent_2, 20, profile_id="alpha")

    # Profile "beta": Mod B = 10, Mod A = 20
    manager.db.profiles.create_profile(game_domain, "beta", "Profile Beta")
    manager.set_mod_deploy_order(game_domain, parent_2, 10, profile_id="beta")
    manager.set_mod_deploy_order(game_domain, parent_1, 20, profile_id="beta")

    # 5. Activate Profile Alpha
    manager.activate_profile(game_domain, "alpha", apply_loadout=False)

    # Verify symlinks in deployment root
    link_0010 = deployment_root / "archive" / "pc" / "mod" / "0010_texture_overhaul.archive"
    link_0020 = deployment_root / "archive" / "pc" / "mod" / "0020_texture_overhaul.archive"

    assert link_0010.is_symlink() and link_0010.resolve() == moda_file.resolve()
    assert link_0020.is_symlink() and link_0020.resolve() == modb_file.resolve()

    assert link_0010.name < link_0020.name
    # Under first_wins, 0010_ loads first and wins (Mod A);
    # under last_wins, 0020_ loads last and wins (Mod B).
    winning_idx = 0 if order_rule == "first_wins" else -1
    expected_alpha_content = (
        "TEXTURE_CONTENT_A" if order_rule == "first_wins" else "TEXTURE_CONTENT_B"
    )
    winning_file = sorted([link_0010, link_0020], key=lambda p: p.name)[winning_idx]
    assert winning_file.read_text(encoding="utf-8") == expected_alpha_content

    # 6. Switch to Profile Beta
    manager.activate_profile(game_domain, "beta", apply_loadout=False)

    # Verify that symlink positions swapped target files
    # Position 0010_ now points to Mod B (modb_file)
    # Position 0020_ now points to Mod A (moda_file)
    assert link_0010.is_symlink() and link_0010.resolve() == modb_file.resolve()
    assert link_0020.is_symlink() and link_0020.resolve() == moda_file.resolve()

    expected_beta_content = (
        "TEXTURE_CONTENT_B" if order_rule == "first_wins" else "TEXTURE_CONTENT_A"
    )
    winning_file_beta = sorted([link_0010, link_0020], key=lambda p: p.name)[winning_idx]
    assert winning_file_beta.read_text(encoding="utf-8") == expected_beta_content

    # 7. Invariant Verification: Staged files remain completely pristine
    assert moda_file.exists() and moda_file.read_text(encoding="utf-8") == "TEXTURE_CONTENT_A"
    assert modb_file.exists() and modb_file.read_text(encoding="utf-8") == "TEXTURE_CONTENT_B"
    assert not (moda_dir / "archive" / "pc" / "mod" / "0010_texture_overhaul.archive").exists()
    assert not (modb_dir / "archive" / "pc" / "mod" / "0020_texture_overhaul.archive").exists()


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
