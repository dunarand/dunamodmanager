"""Validation of explicit provider references and permanent library identities."""

from uuid import uuid4

import pytest

from dunamodmanager.core.models import ModIdentity, ModSourceType, ProviderModReference


@pytest.mark.parametrize(
    ("source", "raw_id", "canonical_id"),
    [
        (ModSourceType.NEXUS, " 00100 ", "100"),
        (ModSourceType.THUNDERSTORE, " Team_Name/Package_Name ", "Team_Name/Package_Name"),
        (ModSourceType.GITHUB, " Owner_Name/Repo.Name ", "Owner_Name/Repo.Name"),
    ],
)
def test_provider_reference_normalizes_without_synthetic_ids(
    source: ModSourceType, raw_id: str, canonical_id: str
) -> None:
    reference = ProviderModReference(" TEST_GAME ", source, raw_id)
    identity = ModIdentity(str(uuid4()), reference.game_domain, source, reference.provider_mod_id)

    assert reference.game_domain == identity.game_domain == "test_game"
    assert reference.provider_mod_id == identity.provider_mod_id == canonical_id
    assert identity.source == source


@pytest.mark.parametrize("game_domain", ["", " ", "Test Game", "../test_game", "test/game"])
def test_invalid_game_domain_cannot_be_used_for_identity(game_domain: str) -> None:
    with pytest.raises(ValueError):
        ProviderModReference(game_domain, ModSourceType.NEXUS, "100")
    with pytest.raises(ValueError):
        ModIdentity(str(uuid4()), game_domain, ModSourceType.OFFSITE)


@pytest.mark.parametrize("provider_mod_id", ["", "0", "000", "-1", "1.0", "１２", "1/2"])
def test_nexus_reference_rejects_invalid_ids(provider_mod_id: str) -> None:
    with pytest.raises(ValueError):
        ProviderModReference("test_game", ModSourceType.NEXUS, provider_mod_id)


@pytest.mark.parametrize("source", [ModSourceType.GITHUB, ModSourceType.THUNDERSTORE])
@pytest.mark.parametrize(
    "provider_mod_id",
    ["", "package", "owner/", "/package", "owner/package/version", "../package", "owner/.."],
)
def test_provider_reference_requires_full_mod_identity(
    source: ModSourceType, provider_mod_id: str
) -> None:
    with pytest.raises(ValueError):
        ProviderModReference("test_game", source, provider_mod_id)


def test_local_identity_requires_no_upstream_reference() -> None:
    with pytest.raises(ValueError):
        ProviderModReference("test_game", ModSourceType.OFFSITE, "100")
    with pytest.raises(ValueError):
        ModIdentity(str(uuid4()), "test_game", ModSourceType.OFFSITE, "100")
    with pytest.raises(ValueError):
        ModIdentity(str(uuid4()), "test_game", ModSourceType.NEXUS)


def test_identity_validates_uuid_instead_of_interpreting_provider_prefixes() -> None:
    with pytest.raises(ValueError):
        ModIdentity("100", "test_game", ModSourceType.NEXUS, "100")
    with pytest.raises(ValueError):
        ModIdentity("github_owner_repo_12345678", "test_game", ModSourceType.GITHUB, "owner/repo")

    mod_uid = uuid4()
    identity = ModIdentity(mod_uid.hex.upper(), "test_game", ModSourceType.OFFSITE)
    assert identity.mod_uid == str(mod_uid)


def test_unknown_source_is_rejected_at_runtime() -> None:
    with pytest.raises(ValueError):
        ProviderModReference("test_game", "unknown", "100")  # type: ignore[arg-type]
