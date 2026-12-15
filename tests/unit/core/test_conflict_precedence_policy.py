"""Tests for conflict precedence policy, first-wins vs last-wins, and external modlist detection.

Validates:
1. Generic first-wins and last-wins conflict winner selection and tier assignment.
2. Selection of either provider in a two-archive resource collision producing the expected winner.
3. Multi-profile isolation and profile-switching consistency for conflict winners.
4. Conservative treatment of existing choices, preserving manual pins on unrelated mods.
5. Detection and non-destructive reconciliation of conflicting external order files (modlist.txt).
6. ASCII sorting behavior of numeric prefixes relative to author leading punctuation (e.g. '!').
"""

from __future__ import annotations

from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.plugins import BaseGamePlugin, DeployOrderConfig, plugin_registry
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
from dunamodmanager.core.services.conflict_service import CollisionType, ConflictService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from tests.unit.identity_support import seed_identity


def _synth_uid(label: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"dmm-test-synth:{label}"))


def _create_test_plugin(
    deployment_root: Path,
    staging_root: Path,
    rule: str = "first_wins",
    conflicting_order_files: list[str] | None = None,
) -> BaseGamePlugin:
    conflicts = (
        conflicting_order_files
        if conflicting_order_files is not None
        else ["archive/pc/mod/modlist.txt"]
    )
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=deployment_root,
        staging_root=staging_root,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            rule=rule,
            target_patterns=["archive/pc/mod/*.archive", "archive/pc/mod/*.xl"],
            prefix_format="{index:04d}_",
            tail_prefix_format="~{index:04d}_",
            step_size=10,
            conflicting_order_files=conflicts,
        ),
    )


@pytest.fixture
def env(isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = isolated_db
    staging_root = tmp_path / "staging" / "Test Game"
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir(parents=True, exist_ok=True)
    staging_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)

    game_domain = "test_game"
    db.profiles.ensure_default_profile(game_domain)
    profile_id = db.profiles.get_active_profile(game_domain)["profile_id"]

    plugin = _create_test_plugin(deployment_root, staging_root, rule="first_wins")
    plugin_registry.register(plugin)

    with ModManager(db=db) as manager:
        yield {
            "db": db,
            "manager": manager,
            "game_domain": game_domain,
            "profile_id": profile_id,
            "deployment_root": deployment_root,
            "staging_root": staging_root,
            "plugin": plugin,
            "tmp_path": tmp_path,
        }


def _seed_mod(
    env: dict,
    label: str,
    file_rel: str,
    content: str,
) -> tuple[str, Path]:
    db: DatabaseManager = env["db"]
    game_domain = env["game_domain"]
    staging_root = env["staging_root"]

    mid = _synth_uid(label)
    seed_identity(db, mid, game_domain)
    stage_dir = staging_root / f"Mod_{label}_{mid}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    target_f = stage_dir / file_rel
    target_f.parent.mkdir(parents=True, exist_ok=True)
    target_f.write_text(content, encoding="utf-8")
    (stage_dir / ".dmm_staged").write_text(f"{label}.zip", encoding="utf-8")

    manifest = DeploymentManifest(
        mod_uid=mid,
        file_name=f"{label}.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path=file_rel,
                source_rel_path=file_rel,
                strategy="symlink",
            )
        ],
    )
    manifest.save(stage_dir / ".dmm_manifest.json")

    db.save_local_file(game_domain, mid, f"{label}.zip", status=ModStatus.ENABLED)
    return mid, target_f


class TestConflictPrecedencePolicy:
    """Verifies selected winner behavior, first-wins vs last-wins rules, and tier placement."""

    def test_first_wins_vs_last_wins_evaluates_correct_order_winner(self, env: dict) -> None:
        """resolve_order_winner chooses min index for first_wins and max index for last_wins."""
        db: DatabaseManager = env["db"]
        game_domain = env["game_domain"]
        profile_id = env["profile_id"]
        plugin = env["plugin"]
        conflict_svc = ConflictService(db, manager=env["manager"])

        mid_a = _synth_uid("A")
        mid_b = _synth_uid("B")
        seed_identity(db, mid_a, game_domain)
        seed_identity(db, mid_b, game_domain)

        db.deploy_order.set_mod_order(game_domain, profile_id, mid_a, 100)
        db.deploy_order.set_mod_order(game_domain, profile_id, mid_b, 900)

        # 1. Under first_wins: lower index (mid_a) takes precedence
        plugin.deploy_order.rule = "first_wins"
        winner_fw = conflict_svc.resolve_order_winner([mid_a, mid_b], game_domain, profile_id)
        assert winner_fw == mid_a

        # 2. Under last_wins: higher index (mid_b) overwrites
        plugin.deploy_order.rule = "last_wins"
        winner_lw = conflict_svc.resolve_order_winner([mid_a, mid_b], game_domain, profile_id)
        assert winner_lw == mid_b

    def test_apply_conflict_resolution_assigns_head_winner_under_first_wins(
        self, env: dict
    ) -> None:
        """apply_conflict_resolution puts winner in HEAD and competitor in TAIL under first_wins."""
        db: DatabaseManager = env["db"]
        game_domain = env["game_domain"]
        profile_id = env["profile_id"]
        plugin = env["plugin"]
        conflict_svc = ConflictService(db, manager=env["manager"])

        plugin.deploy_order.rule = "first_wins"

        mid_1, f1 = _seed_mod(env, "Alpha", "archive/pc/mod/shared.archive", "ALPHA_V1")
        mid_2, f2 = _seed_mod(env, "Beta", "archive/pc/mod/shared.archive", "BETA_V1")

        # Select mid_1 as winner
        conflict_svc.apply_conflict_resolution(
            game_id=game_domain,
            profile_id=profile_id,
            dominant_id=mid_1,
            competing_selectors=[mid_2],
            collision_type=CollisionType.LOAD_ORDER,
        )

        t1 = db.deploy_order.get_mod_tier_info(game_domain, profile_id, mid_1)
        t2 = db.deploy_order.get_mod_tier_info(game_domain, profile_id, mid_2)
        assert t1["tier"] == DeployOrderTier.HEAD
        assert t2["tier"] == DeployOrderTier.TAIL

        # Deployed files on disk: HEAD prefix sorts earlier than TAIL prefix
        dep_files = sorted(
            (env["deployment_root"] / "archive" / "pc" / "mod").glob("*.archive"),
            key=lambda p: p.name,
        )
        assert len(dep_files) == 2
        # First file in ASCII order corresponds to mid_1 (winner)
        assert dep_files[0].resolve() == f1.resolve()
        assert dep_files[1].resolve() == f2.resolve()

    def test_apply_conflict_resolution_selecting_either_provider(self, env: dict) -> None:
        """Selecting either provider in a 2-archive conflict produces the expected winner."""
        db: DatabaseManager = env["db"]
        game_domain = env["game_domain"]
        profile_id = env["profile_id"]
        conflict_svc = ConflictService(db, manager=env["manager"])

        mid_1, f1 = _seed_mod(env, "Provider1", "archive/pc/mod/mesh.archive", "MESH_1")
        mid_2, f2 = _seed_mod(env, "Provider2", "archive/pc/mod/mesh.archive", "MESH_2")

        # Step 1: Select Provider 2 as winner
        conflict_svc.apply_conflict_resolution(
            game_id=game_domain,
            profile_id=profile_id,
            dominant_id=mid_2,
            competing_selectors=[mid_1],
            collision_type=CollisionType.LOAD_ORDER,
        )
        dep_files = sorted(
            (env["deployment_root"] / "archive" / "pc" / "mod").glob("*.archive"),
            key=lambda p: p.name,
        )
        # Provider 2 has HEAD prefix (loads first -> wins)
        assert dep_files[0].resolve() == f2.resolve()
        assert dep_files[1].resolve() == f1.resolve()

        # Step 2: Now switch winner: select Provider 1 as winner
        conflict_svc.apply_conflict_resolution(
            game_id=game_domain,
            profile_id=profile_id,
            dominant_id=mid_1,
            competing_selectors=[mid_2],
            collision_type=CollisionType.LOAD_ORDER,
        )
        dep_files = sorted(
            (env["deployment_root"] / "archive" / "pc" / "mod").glob("*.archive"),
            key=lambda p: p.name,
        )
        # Provider 1 has HEAD prefix (loads first -> wins)
        assert dep_files[0].resolve() == f1.resolve()
        assert dep_files[1].resolve() == f2.resolve()

    def test_profile_switching_and_saved_choices_preserves_winners(self, env: dict) -> None:
        """Profiles maintain independent conflict winner choices across activations."""
        db: DatabaseManager = env["db"]
        game_domain = env["game_domain"]
        manager: ModManager = env["manager"]
        conflict_svc = ConflictService(db, manager=manager)

        mid_a, fa = _seed_mod(env, "ModA", "archive/pc/mod/tex.archive", "TEX_A")
        mid_b, fb = _seed_mod(env, "ModB", "archive/pc/mod/tex.archive", "TEX_B")

        db.profiles.create_profile(game_domain, "prof_a_wins", "Profile A Wins")
        db.profiles.create_profile(game_domain, "prof_b_wins", "Profile B Wins")

        # In prof_a_wins: Mod A dominates Mod B
        conflict_svc.apply_conflict_resolution(
            game_id=game_domain,
            profile_id="prof_a_wins",
            dominant_id=mid_a,
            competing_selectors=[mid_b],
            collision_type=CollisionType.LOAD_ORDER,
        )

        # In prof_b_wins: Mod B dominates Mod A
        conflict_svc.apply_conflict_resolution(
            game_id=game_domain,
            profile_id="prof_b_wins",
            dominant_id=mid_b,
            competing_selectors=[mid_a],
            collision_type=CollisionType.LOAD_ORDER,
        )

        # Activate prof_a_wins: Mod A loads first
        manager.activate_profile(game_domain, "prof_a_wins", apply_loadout=False)
        manager.deploy_order_service.relink_all_orders(game_domain, profile_id="prof_a_wins")
        files_a = sorted(
            (env["deployment_root"] / "archive" / "pc" / "mod").glob("*.archive"),
            key=lambda p: p.name,
        )
        assert files_a[0].resolve() == fa.resolve()
        assert files_a[1].resolve() == fb.resolve()

        # Activate prof_b_wins: Mod B loads first
        manager.activate_profile(game_domain, "prof_b_wins", apply_loadout=False)
        manager.deploy_order_service.relink_all_orders(game_domain, profile_id="prof_b_wins")
        files_b = sorted(
            (env["deployment_root"] / "archive" / "pc" / "mod").glob("*.archive"),
            key=lambda p: p.name,
        )
        assert files_b[0].resolve() == fb.resolve()
        assert files_b[1].resolve() == fa.resolve()


class TestConservativeExistingChoicesAndManualPins:
    """Verifies that intentional manual pins are preserved and not blindly reversed."""

    def test_manual_pins_preserved_during_conflict_resolution(self, env: dict) -> None:
        """Manual pins on third-party framework or patch mods are preserved."""
        db: DatabaseManager = env["db"]
        game_domain = env["game_domain"]
        profile_id = env["profile_id"]
        conflict_svc = ConflictService(db, manager=env["manager"])

        # Pinned framework in HEAD
        mid_framework = _synth_uid("Framework")
        seed_identity(db, mid_framework, game_domain)
        db.deploy_order.set_mod_tier(game_domain, profile_id, mid_framework, DeployOrderTier.HEAD)

        # Pinned patch in TAIL
        mid_patch = _synth_uid("Patch")
        seed_identity(db, mid_patch, game_domain)
        db.deploy_order.set_mod_tier(game_domain, profile_id, mid_patch, DeployOrderTier.TAIL)

        # Two competing mods in BODY
        mid_1, _ = _seed_mod(env, "Comp1", "archive/pc/mod/core.archive", "V1")
        mid_2, _ = _seed_mod(env, "Comp2", "archive/pc/mod/core.archive", "V2")

        # Resolve conflict between Comp1 and Comp2
        conflict_svc.apply_conflict_resolution(
            game_id=game_domain,
            profile_id=profile_id,
            dominant_id=mid_1,
            competing_selectors=[mid_2],
            collision_type=CollisionType.LOAD_ORDER,
        )

        # Framework must still be in HEAD; patch must still be in TAIL
        fw_info = db.deploy_order.get_mod_tier_info(game_domain, profile_id, mid_framework)
        patch_info = db.deploy_order.get_mod_tier_info(game_domain, profile_id, mid_patch)
        assert fw_info["tier"] == DeployOrderTier.HEAD
        assert patch_info["tier"] == DeployOrderTier.TAIL


class TestConflictingExternalOrderSources:
    """Verifies detection of external order files without editing them."""

    def test_get_conflicting_order_sources_detects_existing_modlist(self, env: dict) -> None:
        """get_conflicting_order_sources detects modlist.txt in deployment root."""
        deploy_service: DeployOrderService = env["manager"].deploy_order_service
        deployment_root: Path = env["deployment_root"]
        game_domain = env["game_domain"]

        modlist_file = deployment_root / "archive" / "pc" / "mod" / "modlist.txt"
        modlist_file.parent.mkdir(parents=True, exist_ok=True)
        modlist_file.write_text("mod1.archive\nmod2.archive\n", encoding="utf-8")

        found = deploy_service.get_conflicting_order_sources(game_domain)
        assert len(found) == 1
        assert found[0].resolve() == modlist_file.resolve()
        assert modlist_file.read_text(encoding="utf-8") == "mod1.archive\nmod2.archive\n"


class TestAuthorLeadingPunctuationAsciiBehavior:
    """Verifies ASCII ordering rules for author leading punctuation vs numeric HEAD prefixes."""

    def test_numeric_head_prefix_vs_leading_punctuation(self) -> None:
        """Numeric prefix (0001_) sorts after '!' but before alphanumeric standard names."""
        author_bang = "!HighPriorityMod.archive"
        numeric_head = "0001_FrameworkMod.archive"
        standard_body = "StandardMod.archive"

        sorted_order = sorted([standard_body, numeric_head, author_bang])
        # In ASCII: '!' (ASCII 33) < '0' (ASCII 48) < 'S' (ASCII 83)
        assert sorted_order[0] == author_bang
        assert sorted_order[1] == numeric_head
        assert sorted_order[2] == standard_body
