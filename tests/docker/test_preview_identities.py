"""In-process simulations keep UUID parents, activities and components distinct."""

from uuid import UUID

from dunamodmanager.core.dev.fixtures import (
    create_fake_activity_feed,
    create_fake_download_jobs,
    create_synthetic_conflict_mods,
    create_synthetic_conflict_report,
    create_synthetic_mod_library,
    create_synthetic_staged_conflicts,
)
from dunamodmanager.core.dev.harness import DevHarness
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.plugins.models import DeploymentManifest


def test_preview_parent_allocations_survive_refresh_and_remain_game_scoped():
    first = create_synthetic_mod_library(3, "test_game")
    refreshed = create_synthetic_mod_library(4, "test_game")
    other = create_synthetic_mod_library(3, "other_game")
    assert len(first) == 3
    assert [row["mod_uid"] for row in first] == [row["mod_uid"] for row in refreshed[:3]]
    assert not {row["mod_uid"] for row in first} & {row["mod_uid"] for row in other}
    for row in first + other:
        assert str(UUID(row["mod_uid"])) == row["mod_uid"]
        assert row["source"] == "offsite" and row["provider_mod_id"] is None
        assert row["url"] == ""


def test_preview_activity_dismissal_uses_activity_uuid_not_file_id():
    harness = DevHarness()
    first = harness.get_fake_activity_feed("test_game")
    assert len(first) == 5
    assert harness.dismiss_fake_activity(first[0]["activity_uid"])
    assert len(harness.get_fake_activity_feed("test_game")) == 4
    other = harness.get_fake_activity_feed("other_game")
    assert len(other) == 5
    assert first[0]["file_id"] == other[0]["file_id"]
    assert first[0]["activity_uid"] != other[0]["activity_uid"]
    assert len(create_fake_activity_feed("test_game")) == 5


def test_preview_download_jobs_have_parent_uuid_and_independent_file_id():
    jobs = create_fake_download_jobs()
    assert len(jobs) == 2 and jobs[0].mod_uid != jobs[1].mod_uid
    for job in jobs:
        assert str(UUID(job.mod_uid)) == job.mod_uid
        assert job.file_id != job.mod_uid


def test_conflict_previews_share_parent_uuid_but_distinguish_components(tmp_path):
    mods = create_synthetic_conflict_mods("test_game")
    report = create_synthetic_conflict_report("test_game")
    physical = report.physical_collisions[0]
    assert {ModComponent.from_key(key).mod_uid for key in physical.competing_selectors} == {
        mods[0]["mod_uid"],
        mods[1]["mod_uid"],
    }
    variants = [
        ModComponent.from_key(key) for key in report.variant_collisions[0].competing_selectors
    ]
    assert len(variants) == 2 and variants[0].source_folder != variants[1].source_folder
    assert variants[0].mod_uid == variants[1].mod_uid == mods[2]["mod_uid"]
    folders = create_synthetic_staged_conflicts(tmp_path / "staging", "test_game")
    manifests = [
        DeploymentManifest.from_json((p / ".dmm_manifest.json").read_text()) for p in folders
    ]
    assert {manifest.mod_uid for manifest in manifests} == {row["mod_uid"] for row in mods[:2]}
