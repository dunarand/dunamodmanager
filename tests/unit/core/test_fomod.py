import errno
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from dunamodmanager.core import fomod, metadata_limits
from dunamodmanager.core.archive import extract_archive
from dunamodmanager.core.fomod import (
    FOMODConfig,
    FOMODFileInstall,
    FOMODStep,
    apply_fomod_installation,
    evaluate_dependencies,
    is_step_visible,
    normalize_fomod_path,
    parse_fomod,
    read_fomod_file_states,
)
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.recipe_plan import build_transformation_plan
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService


def test_staged_fomod_document_and_structure_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".dmm_fomod" / "ModuleConfig.xml"
    config.parent.mkdir()
    doc = "<config><moduleName>Example</moduleName><installSteps/></config>".encode("utf-16")
    config.write_bytes(doc)
    assert parse_fomod(tmp_path).module_name == "Example"

    with monkeypatch.context() as limits:
        limits.setattr(metadata_limits, "MAX_FOMOD_CONFIG_BYTES", len(doc) - 1)
        with pytest.raises(metadata_limits.MetadataLimitError, match="size limit"):
            parse_fomod(tmp_path)
    monkeypatch.setattr(metadata_limits, "MAX_XML_NODES", 2)
    with pytest.raises(metadata_limits.MetadataLimitError, match="structure limit"):
        parse_fomod(tmp_path)
    assert config.read_bytes() == doc


@pytest.mark.parametrize(
    ("limit", "value", "destination", "error"),
    [
        ("MAX_FOMOD_CLONE_BYTES", 5, "mods", "byte limit"),
        ("MAX_FOMOD_OUTPUT_BYTES", 5, "mods/copy", "byte limit"),
        ("MAX_FOMOD_OUTPUT_ENTRIES", 2, "mods/copy", "entry limit"),
        ("MAX_FOMOD_WORK_ENTRIES", 8, "mods", "work limit"),
    ],
)
def test_fomod_expansion_refuses_before_any_clone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    value: int,
    destination: str,
    error: str,
) -> None:
    staging = tmp_path / "mods" / "staging"
    for folder in ("first", "second"):
        (staging / folder).mkdir(parents=True)
        (staging / folder / "payload.bin").write_text(folder[:3])
    monkeypatch.setattr(fomod, limit, value)

    def unexpected_link(*args, **kwargs):
        pytest.fail("The refused expansion attempted to clone a file")

    monkeypatch.setattr(fomod.os, "link", unexpected_link)
    installs = [
        FOMODFileInstall("first", "mods", priority=0, is_folder=True),
        FOMODFileInstall("second", destination, priority=1, is_folder=True),
    ]
    with pytest.raises(ValueError, match=error):
        apply_fomod_installation(staging, installs)
    assert (staging / "first" / "payload.bin").read_text() == "fir"
    assert (staging / "second" / "payload.bin").read_text() == "sec"
    assert set(staging.parent.iterdir()) == {staging}


def test_fomod_copy_fallback_preserves_priority_and_charges_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "mods" / "staging"
    staging.mkdir(parents=True)
    for name in ("low", "mid", "top"):
        (staging / name).write_text(name)
    installs = [
        FOMODFileInstall("mid", "out.bin", priority=3),
        FOMODFileInstall("low", "out.bin", priority=1),
        FOMODFileInstall("top", "out.bin", priority=3),
    ]
    attempted_links = []

    def require_copy(source, target):
        attempted_links.append(source.name)
        raise OSError(errno.EXDEV, "Different file systems")

    monkeypatch.setattr(fomod.os, "link", require_copy)
    monkeypatch.setattr(fomod, "MAX_FOMOD_OUTPUT_BYTES", 3)
    monkeypatch.setattr(fomod, "MAX_FOMOD_CLONE_BYTES", 9)
    deployed = apply_fomod_installation(staging, installs)
    assert attempted_links == ["low", "mid", "top"]
    assert deployed == [staging / "out.bin"] * 3
    assert deployed[-1].read_text() == "top"
    assert set(staging.parent.iterdir()) == {staging}


@pytest.mark.parametrize("failure", [errno.ENOSPC, errno.EACCES, "source_growth"])
def test_fomod_copy_failure_cleans_candidate_and_preserves_previous_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: int | str
) -> None:
    staging = tmp_path / "mods" / "staging"
    staging.mkdir(parents=True)
    source = staging / "source.bin"
    source.write_bytes(b"abc")
    (staging / "prior.bin").write_bytes(b"prior")
    original_copy = fomod._copy_fomod_file
    copied = []

    def require_copy(src, target):
        raise OSError(errno.EXDEV, "Different file systems")

    def copy_then_fail(src, target, size):
        original_copy(src, target, size)
        copied.append(target)
        if failure == "source_growth":
            # The next fallback must refuse growth beyond its reserved bytes.
            if len(copied) == 1:
                source.write_bytes(b"grown")
        else:
            raise OSError(failure, "Copy interrupted")

    monkeypatch.setattr(fomod.os, "link", require_copy)
    monkeypatch.setattr(fomod, "_copy_fomod_file", copy_then_fail)
    installs = [FOMODFileInstall("source.bin", name) for name in ("one.bin", "two.bin")]
    error_type = ValueError if failure == "source_growth" else OSError
    with pytest.raises(error_type):
        apply_fomod_installation(staging, installs)
    assert copied and all(not target.exists() for target in copied)
    assert (staging / "prior.bin").read_bytes() == b"prior"
    assert not (staging / "one.bin").exists()
    assert set(staging.parent.iterdir()) == {staging}


@pytest.mark.parametrize("prefix_asterisk", [True, False])
def test_fomod_plugin_conditions_use_game_files_and_activation(
    test_plugin, tmp_path: Path, prefix_asterisk: bool
):
    root = test_plugin.deployment_root
    data = root / "Data"
    data.mkdir()
    test_plugin.deploy_order = DeployOrderConfig(
        enabled=True,
        strategy="plugins_txt",
        plugins_txt_path="plugins.txt",
        ccc_file_path="official.ccc",
        prefix_active_asterisk=prefix_asterisk,
        hardcoded_masters=["Base.esm"],
    )
    for name in ("Active.esp", "Inactive.esp", "Omitted.esp", "Base.esm", "Official.esl"):
        (data / name).touch()
    (root / "official.ccc").write_text("official.esl\n")
    (data / "Broken.esp").symlink_to(tmp_path / "absent")
    (data / "Outside").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "outside.esp").touch()
    patches = root / "Data" / "Scripts"
    patches.mkdir()
    staged_file = tmp_path / "staged-script"
    staged_file.touch()
    (patches / "Script.bin").symlink_to(staged_file)
    plugin_list = root / "plugins.txt"
    plugin_list.write_text(
        ("*active.esp\ninactive.esp\n*Missing.esp\n" if prefix_asterisk else "active.esp\n")
    )
    step_names = {
        r"DATA\Active.esp": "Active",
        "Inactive.esp": "Inactive",
        "Omitted.esp": "Inactive",
        "Missing.esp": "Missing",
        "Broken.esp": "Missing",
        "Base.esm": "Active",
        "Official.esl": "Active",
        r"Scripts\Script.bin": "Active",
        "../outside.esp": None,
        "Outside/outside.esp": None,
    }
    steps = [
        FOMODStep(
            f"{name} {state}",
            ET.fromstring(
                '<visible><dependencies operator="And"><dependencies operator="Or">'
                f'<fileDependency file="{name}" state="{state}" />'
                "</dependencies></dependencies></visible>"
            ),
        )
        for name in step_names
        for state in ("Active", "Inactive", "Missing")
    ]
    config = FOMODConfig("Options", steps=steps)
    states = read_fomod_file_states(config, test_plugin.game_id)
    assert {step.name for step in steps if is_step_visible(step, {}, states)} == {
        f"{name} {state}" for name, state in step_names.items() if state
    }
    plugin_list.unlink()
    states = read_fomod_file_states(config, test_plugin.game_id)
    assert {step.name for step in steps if is_step_visible(step, {}, states)} == {
        "Missing.esp Missing",
        "Broken.esp Missing",
        "Base.esm Active",
        "Official.esl Active",
        r"Scripts\Script.bin Active",
    }


@pytest.mark.parametrize("inaccessible", ["file", "directory"])
def test_saved_fomod_recipe_uses_current_file_conditions_and_required_options(
    test_plugin, tmp_path: Path, monkeypatch, inaccessible
):
    root = test_plugin.deployment_root
    (root / "Reference.bin").touch()
    staging = tmp_path / "staging"
    (staging / "fomod").mkdir(parents=True)
    (staging / "fomod" / "ModuleConfig.xml").write_text("""
        <config><installSteps><installStep name="Compatibility">
          <visible><fileDependency file="reference.bin" state="Active"/></visible>
          <group name="Patches" type="SelectAny">
            <plugin name="Required patch">
              <typeDescriptor><type name="Required"/></typeDescriptor>
              <conditionFlags><flag name="patch">yes</flag></conditionFlags>
              <files><file source="REQUIRED.txt" destination="patches/required.txt"/></files>
            </plugin>
          </group>
        </installStep></installSteps>
        <conditionalFileInstalls><pattern>
          <dependencies><fileDependency file="reference.bin" state="Active"/>
            <flagDependency flag="patch" value="yes"/>
          </dependencies>
          <files><file source="present.txt" destination="patches/present.txt"/></files>
        </pattern><pattern>
          <dependencies><fileDependency file="reference.bin" state="Missing"/></dependencies>
          <files><file source="missing.txt" destination="patches/missing.txt"/></files>
        </pattern></conditionalFileInstalls></config>
    """)
    for name in ("required.txt", "present.txt", "missing.txt"):
        (staging / name).write_text(name)
    recipe = StagingRecipe(
        game_id=test_plugin.game_id,
        mod_uid="96ea40ef-06a4-4e95-a8b1-46678f229fcb",
        recipe_type=RecipeType.FOMOD,
        fomod_selections={},
    )
    files = ["required.txt", "present.txt", "missing.txt"]
    assert build_transformation_plan(files, recipe, staging).resulting_files == [
        "patches/present.txt",
        "patches/required.txt",
    ]

    stat = Path.stat

    def denied(path: Path, *args, **kwargs):
        if path == (root / "Reference.bin" if inaccessible == "file" else root):
            raise PermissionError("test file is inaccessible")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "stat", denied)
        assert build_transformation_plan(files, recipe, staging).resulting_files == []

    (root / "Reference.bin").unlink()
    assert build_transformation_plan(files, recipe, staging).resulting_files == [
        "patches/missing.txt"
    ]
    installed = StagingRecipeService(None).apply_recipe_to_staging(staging, recipe)
    assert [path.relative_to(staging).as_posix() for path in installed] == ["patches/missing.txt"]
    assert (staging / "patches" / "missing.txt").read_text() == "missing.txt"


@pytest.mark.parametrize(
    "destination", [".dmm_manifest.json", "variant/.dmm_staged", r".dmm_fomod\config"]
)
def test_fomod_cannot_rename_payload_to_manager_metadata(tmp_path: Path, destination: str):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "payload.json").write_text('{"deployed_files": []}')
    (staging / ".dmm_manifest.json").write_text("trusted history")
    with pytest.raises(ValueError, match="reserved manager metadata"):
        apply_fomod_installation(staging, [FOMODFileInstall("payload.json", destination)])
    assert (staging / ".dmm_manifest.json").read_text() == "trusted history"
    assert (staging / "payload.json").exists()
    assert not list(tmp_path.glob("staging.fomod_*"))


def test_fomod_folder_copy_rejects_reserved_members(tmp_path: Path):
    staging = tmp_path / "staging"
    payload = staging / "options" / "nested"
    payload.mkdir(parents=True)
    (payload / ".dmm_manifest.json").write_text("untrusted history")
    (staging / ".dmm_manifest.json").write_text("trusted history")

    with pytest.raises(ValueError, match="reserved manager metadata"):
        apply_fomod_installation(staging, [FOMODFileInstall("options", "", is_folder=True)])

    assert (staging / ".dmm_manifest.json").read_text() == "trusted history"
    assert (payload / ".dmm_manifest.json").read_text() == "untrusted history"
    assert not (staging / "nested").exists()
    assert not list(tmp_path.glob("staging.fomod_*"))


def test_normalize_fomod_path():
    assert (
        normalize_fomod_path(r"fomod\car\archive\pc\mod\file.xl")
        == "fomod/car/archive/pc/mod/file.xl"
    )
    assert normalize_fomod_path("/leading/slash/") == "leading/slash"
    assert normalize_fomod_path("   spaced/path   ") == "spaced/path"


def test_evaluate_dependencies_flags():
    xml_str = """
    <dependencies operator="And">
        <flagDependency flag="my_flag" value="On" />
        <flagDependency flag="other_flag" value="Yes" />
    </dependencies>
    """
    elem = ET.fromstring(xml_str)
    assert evaluate_dependencies(elem, {"my_flag": "On", "other_flag": "Yes"})
    assert evaluate_dependencies(elem, {"my_flag": "on", "other_flag": "yes"})  # case-insensitive
    assert not evaluate_dependencies(elem, {"my_flag": "Off", "other_flag": "Yes"})
    assert not evaluate_dependencies(elem, {"my_flag": "On"})


def test_evaluate_dependencies_or_and_nested():
    xml_str = """
    <dependencies operator="Or">
        <flagDependency flag="mode" value="turbo" />
        <dependencies operator="And">
            <flagDependency flag="mode" value="eco" />
            <flagDependency flag="stage" value="2" />
        </dependencies>
    </dependencies>
    """
    elem = ET.fromstring(xml_str)
    assert evaluate_dependencies(elem, {"mode": "turbo"})
    assert evaluate_dependencies(elem, {"mode": "eco", "stage": "2"})
    assert not evaluate_dependencies(elem, {"mode": "eco", "stage": "1"})
    assert not evaluate_dependencies(elem, {"mode": "off"})


def test_evaluate_visible_tag():
    xml_str = """
    <visible>
        <dependencies operator="And">
            <flagDependency flag="tuning" value="On" />
        </dependencies>
    </visible>
    """
    elem = ET.fromstring(xml_str)
    assert evaluate_dependencies(elem, {"tuning": "On"})
    assert not evaluate_dependencies(elem, {"tuning": "Off"})


@pytest.mark.parametrize("destination", [' destination=""', ""])
def test_fomod_root_folder_destinations_install_all_selected_sources(tmp_path: Path, destination):
    staging = tmp_path / "staging"
    (staging / "fomod").mkdir(parents=True)
    (staging / "fomod/ModuleConfig.xml").write_text(f"""
        <config><requiredInstallFiles><folder source="core"{destination}/>
        </requiredInstallFiles><installSteps><installStep name="Options">
        <group name="Variants" type="SelectExactlyOne"><plugin name="Selected">
        <files><folder source="selected"{destination}/></files>
        <conditionFlags><flag name="extra">yes</flag></conditionFlags></plugin>
        <plugin name="Other"><files><folder source="other"{destination}/></files></plugin>
        </group></installStep></installSteps><conditionalFileInstalls><patterns><pattern>
        <dependencies><flagDependency flag="extra" value="yes"/></dependencies>
        <files><folder source="conditional"{destination}/></files>
        </pattern></patterns></conditionalFileInstalls></config>
    """)
    contents = {
        "core/mods/base.bin": "required",
        "selected/mods/selected.bin": "selected",
        "other/mods/other.bin": "unselected",
        "conditional/mods/extra.bin": "conditional",
    }
    for name, data in contents.items():
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="00000000-0000-4000-8000-000000000123",
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Options": ["Selected"]},
    )
    plan = build_transformation_plan(list(contents), recipe, staging_dir=staging)
    config = parse_fomod(staging)
    assert config is not None
    installs = fomod.get_fomod_recipe_installs(config, recipe.fomod_selections, {}, {})
    files = apply_fomod_installation(staging, installs)

    expected = {"mods/base.bin", "mods/selected.bin", "mods/extra.bin"}
    assert set(plan.resulting_files) == expected
    assert {p.relative_to(staging).as_posix() for p in files} == expected
    assert {p.name: p.read_text() for p in files} == {
        "base.bin": "required",
        "selected.bin": "selected",
        "extra.bin": "conditional",
    }
    assert (staging / ".dmm_fomod/ModuleConfig.xml").is_file()
    assert not (staging / "mods/other.bin").exists()


def test_parse_fomod_utf16(tmp_path: Path):
    fomod_dir = tmp_path / "fomod"
    fomod_dir.mkdir(parents=True)
    config_xml = fomod_dir / "ModuleConfig.xml"

    xml_content = """<?xml version="1.0" encoding="utf-16"?>
    <config>
        <moduleName>Sample Test Mod</moduleName>
        <moduleImage path="fomod\\header.jpg" />
        <requiredInstallFiles>
            <file source="fomod\\base.bin" destination="core\\base.bin" />
            <folder source="fomod\\data" destination="data" priority="1" />
        </requiredInstallFiles>
        <installSteps order="Explicit">
            <installStep name="Step 1">
                <visible>
                    <dependencies operator="And">
                        <flagDependency flag="enable_step1" value="True" />
                    </dependencies>
                </visible>
                <optionalFileGroups order="Explicit">
                    <group name="Colors" type="SelectExactlyOne">
                        <plugins order="Explicit">
                            <plugin name="Red">
                                <description>Red skin</description>
                                <image path="fomod\\red.png" />
                                <conditionFlags>
                                    <flag name="color">Red</flag>
                                </conditionFlags>
                                <typeDescriptor>
                                    <type name="Recommended" />
                                </typeDescriptor>
                                <files>
                                    <file
                                        source="fomod\\red.xl"
                                        destination="archive\\pc\\mod\\red.xl"
                                    />
                                </files>
                            </plugin>
                        </plugins>
                    </group>
                </optionalFileGroups>
            </installStep>
        </installSteps>
        <conditionalFileInstalls>
            <patterns>
                <pattern>
                    <dependencies operator="And">
                        <flagDependency flag="color" value="Red" />
                    </dependencies>
                    <files>
                        <file source="fomod\\red_tweak.yaml"
                              destination="r6\\tweaks\\red.yaml" />
                    </files>
                </pattern>
            </patterns>
        </conditionalFileInstalls>
    </config>
    """
    config_xml.write_bytes(xml_content.encode("utf-16"))

    config = parse_fomod(tmp_path)
    assert config is not None
    assert config.module_name == "Sample Test Mod"
    assert config.module_image == "fomod/header.jpg"
    assert len(config.required_files) == 2
    assert config.required_files[0].source == "fomod/base.bin"
    assert config.required_files[0].destination == "core/base.bin"
    assert config.required_files[1].is_folder is True

    assert len(config.steps) == 1
    step = config.steps[0]
    assert step.name == "Step 1"
    assert is_step_visible(step, {"enable_step1": "True"})
    assert not is_step_visible(step, {"enable_step1": "False"})

    assert len(step.groups) == 1
    group = step.groups[0]
    assert group.name == "Colors"
    assert group.group_type == "SelectExactlyOne"
    assert len(group.plugins) == 1

    plugin = group.plugins[0]
    assert plugin.name == "Red"
    assert plugin.description == "Red skin"
    assert plugin.image_path == "fomod/red.png"
    assert plugin.type_name == "Recommended"
    assert plugin.condition_flags == {"color": "Red"}
    assert len(plugin.files) == 1
    assert plugin.files[0].source == "fomod/red.xl"

    assert len(config.conditional_patterns) == 1
    cond = config.conditional_patterns[0]
    assert evaluate_dependencies(cond.dependencies, {"color": "Red"})
    assert len(cond.files) == 1


@pytest.mark.parametrize("metadata_dir", ["fomod", "Fomod", "FOMOD"])
def test_fomod_installation_caches_metadata_regardless_of_folder_case(
    tmp_path: Path, metadata_dir: str
) -> None:
    staging = tmp_path / "staging"
    (staging / metadata_dir).mkdir(parents=True)
    (staging / metadata_dir / "ModuleConfig.xml").write_text("<config/>")
    (staging / "option.bin").write_text("option")

    apply_fomod_installation(staging, [FOMODFileInstall("option.bin", "payload.bin")])

    assert (staging / "payload.bin").read_text() == "option"
    assert (staging / ".dmm_fomod" / "ModuleConfig.xml").read_text() == "<config/>"


def test_fomod_installation_rolls_back_with_enclosing_deployment_transaction(
    tmp_path: Path,
) -> None:
    from dunamodmanager.core.staging import deployment_transaction

    staging = tmp_path / "staging"
    (staging / "fomod").mkdir(parents=True)
    (staging / "fomod" / "ModuleConfig.xml").write_text("<config/>")
    (staging / "original.bin").write_text("before")
    (staging / "option.bin").write_text("after")

    with pytest.raises(RuntimeError, match="downstream deploy failure"):
        with deployment_transaction():
            apply_fomod_installation(staging, [FOMODFileInstall("option.bin", "payload.bin")])
            assert (staging / "payload.bin").read_text() == "after"
            raise RuntimeError("downstream deploy failure")

    assert (staging / "original.bin").read_text() == "before"
    assert not (staging / "payload.bin").exists()


def test_apply_fomod_installation(tmp_path: Path):
    staging = tmp_path / "my_mod_staging"
    staging.mkdir()

    fomod_src = staging / "fomod" / "variants"
    fomod_src.mkdir(parents=True)
    file1 = fomod_src / "skin.png"
    file1.write_text("skin content", encoding="utf-8")

    folder_src = staging / "fomod" / "assets"
    folder_src.mkdir(parents=True)
    (folder_src / "sound.wav").write_text("audio data", encoding="utf-8")

    unused_file = staging / "fomod" / "unused.txt"
    unused_file.write_text("unused", encoding="utf-8")

    marker = staging / ".dmm_staged"
    marker.write_text("mod_archive.zip", encoding="utf-8")

    installs = [
        FOMODFileInstall(
            source="fomod/variants/skin.png",
            destination="textures/skin.png",
            priority=0,
        ),
        FOMODFileInstall(
            source="fomod/assets",
            destination="sounds",
            priority=1,
            is_folder=True,
        ),
    ]

    deployed = apply_fomod_installation(staging, installs)
    assert len(deployed) >= 2

    assert (staging / "textures" / "skin.png").is_file()
    assert (staging / "textures" / "skin.png").read_text() == "skin content"
    assert (staging / "sounds" / "sound.wav").is_file()
    assert (staging / "sounds" / "sound.wav").read_text() == "audio data"

    # Verify that fomod/ and unused files were cleaned up
    assert not (staging / "fomod").exists()

    # Verify .dmm_staged was preserved
    assert (staging / ".dmm_staged").is_file()
    assert (staging / ".dmm_staged").read_text() == "mod_archive.zip"

    # Verify FOMOD metadata was cached into .dmm_fomod
    assert (staging / ".dmm_fomod").is_dir()
    assert (staging / ".dmm_fomod" / "variants" / "skin.png").is_file()


def test_find_module_config_cached_fomod(tmp_path: Path):
    staging = tmp_path / "cached_staging"
    staging.mkdir()

    cache_dir = staging / ".dmm_fomod"
    cache_dir.mkdir()
    (cache_dir / "ModuleConfig.xml").write_text("<config/>", encoding="utf-8")

    from dunamodmanager.core.fomod import find_module_config

    found = find_module_config(staging)
    assert found is not None
    assert found.name == "ModuleConfig.xml"
    assert found.parent == cache_dir


def test_apply_fomod_zip_slip_protection(tmp_path: Path):
    staging = tmp_path / "staging" / "test_mod"
    staging.mkdir(parents=True)
    existing = staging / "test.txt"
    existing.write_text("data", encoding="utf-8")

    malicious_install = [
        FOMODFileInstall(
            source="test.txt",
            destination="../../outside.txt",
        )
    ]
    with pytest.raises(ValueError, match="Path traversal"):
        apply_fomod_installation(staging, malicious_install)
    assert not (tmp_path / "outside.txt").exists()
    assert existing.read_text(encoding="utf-8") == "data"


def _create_synthetic_multistep_fomod_archive(archive_path: Path) -> Path:
    """Create a hermetic synthetic multi-step FOMOD zip archive for testing."""
    module_config_xml = """<?xml version="1.0" encoding="utf-8"?>
<config>
    <moduleName>Synthetic Multi-Step Overhaul</moduleName>
    <installSteps order="Explicit">
        <installStep name="intro">
            <optionalFileGroups order="Explicit">
                <group name="Base Features" type="SelectExactlyOne">
                    <plugins order="Explicit">
                        <plugin name="install tuning parts">
                            <description>Enable advanced vehicle tuning parts</description>
                            <conditionFlags>
                                <flag name="btuning_parts">On</flag>
                            </conditionFlags>
                            <files>
                                <file
                                    source="fomod/base/core_base.bin"
                                    destination="bin/core_base.bin"
                                />
                                <file
                                    source="fomod/scripts/main.lua"
                                    destination="scripts/main.lua"
                                />
                                <file
                                    source="fomod/tweaks/config.yaml"
                                    destination="config/settings.yaml"
                                />
                            </files>
                        </plugin>
                        <plugin name="stock parts">
                            <description>Retain default vehicle components</description>
                            <files>
                                <file source="fomod/base/stock.bin" destination="bin/stock.bin" />
                            </files>
                        </plugin>
                    </plugins>
                </group>
            </optionalFileGroups>
        </installStep>
        <installStep name="tuning parts">
            <visible>
                <dependencies operator="And">
                    <flagDependency flag="btuning_parts" value="On" />
                </dependencies>
            </visible>
            <optionalFileGroups order="Explicit">
                <group name="Color Presets" type="SelectExactlyOne">
                    <plugins order="Explicit">
                        <plugin name="p11_yellow preset">
                            <files>
                                <file
                                    source="fomod/options/yellow.bin"
                                    destination="textures/yellow.bin"
                                />
                            </files>
                        </plugin>
                        <plugin name="p12_blue preset">
                            <files>
                                <file
                                    source="fomod/options/blue.bin"
                                    destination="textures/blue.bin"
                                />
                            </files>
                        </plugin>
                    </plugins>
                </group>
                <group name="Rear Equipment" type="SelectAny">
                    <plugins order="Explicit">
                        <plugin name="parachutes kit">
                            <files>
                                <file
                                    source="fomod/options/parachutes.bin"
                                    destination="models/parachutes.bin"
                                />
                            </files>
                        </plugin>
                    </plugins>
                </group>
                <group name="Tire Options" type="SelectAny">
                    <plugins order="Explicit">
                        <plugin name="lettering decals">
                            <files>
                                <file
                                    source="fomod/options/lettering.bin"
                                    destination="textures/lettering.bin"
                                />
                            </files>
                        </plugin>
                    </plugins>
                </group>
                <group name="Wheel Variants" type="SelectExactlyOne">
                    <plugins order="Explicit">
                        <plugin name="wh10 wheels">
                            <files>
                                <file
                                    source="fomod/options/wh10.bin"
                                    destination="models/wh10.bin"
                                />
                            </files>
                        </plugin>
                    </plugins>
                </group>
            </optionalFileGroups>
        </installStep>
        <installStep name="audio options">
            <optionalFileGroups order="Explicit">
                <group name="Sound Effects" type="SelectAny">
                    <plugins order="Explicit">
                        <plugin name="enhanced audio">
                            <files>
                                <file
                                    source="fomod/audio/sfx.bin"
                                    destination="audio/sfx.bin"
                                />
                            </files>
                        </plugin>
                    </plugins>
                </group>
            </optionalFileGroups>
        </installStep>
        <installStep name="extra docs">
            <optionalFileGroups order="Explicit">
                <group name="Documentation" type="SelectAny">
                    <plugins order="Explicit">
                        <plugin name="manual">
                            <files>
                                <file
                                    source="fomod/docs/manual.txt"
                                    destination="docs/manual.txt"
                                />
                            </files>
                        </plugin>
                    </plugins>
                </group>
            </optionalFileGroups>
        </installStep>
    </installSteps>
</config>
"""
    payload = {
        "fomod/ModuleConfig.xml": module_config_xml.encode("utf-8"),
        "fomod/base/core_base.bin": b"BASE_BINARY_DATA",
        "fomod/base/stock.bin": b"STOCK_DATA",
        "fomod/scripts/main.lua": b"-- Lua script content",
        "fomod/tweaks/config.yaml": b"tuning: true\nenabled: true\n",
        "fomod/options/yellow.bin": b"YELLOW_TEXTURE_BYTES",
        "fomod/options/blue.bin": b"BLUE_TEXTURE_BYTES",
        "fomod/options/parachutes.bin": b"PARACHUTE_MODEL_BYTES",
        "fomod/options/lettering.bin": b"LETTERING_TEXTURE_BYTES",
        "fomod/options/wh10.bin": b"WH10_WHEEL_MODEL_BYTES",
        "fomod/audio/sfx.bin": b"AUDIO_SFX_BYTES",
        "fomod/docs/manual.txt": b"Manual text content",
    }
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, data in payload.items():
            zf.writestr(rel_path, data)
    return archive_path


def test_multistep_fomod_archive_extraction_and_selection(tmp_path: Path):
    """Verify end-to-end multi-step FOMOD archive extraction, flag-conditioned step
    visibility, option selection, and atomic staging deployment.
    """
    archive_path = tmp_path / "synthetic_fomod.zip"
    _create_synthetic_multistep_fomod_archive(archive_path)

    staging = tmp_path / "staging"
    staging.mkdir()
    extract_archive(archive_path, staging)

    fomod_cfg = parse_fomod(staging)
    assert fomod_cfg is not None
    assert fomod_cfg.module_name == "Synthetic Multi-Step Overhaul"
    assert len(fomod_cfg.steps) == 4

    # Step 0: intro
    step0 = fomod_cfg.steps[0]
    assert step0.name == "intro"
    intro_group = step0.groups[0]
    assert intro_group.group_type == "SelectExactlyOne"
    # Choose "install tuning parts" -> sets btuning_parts = "On"
    tuning_choice = intro_group.plugins[0]
    assert tuning_choice.name == "install tuning parts"
    assert tuning_choice.condition_flags == {"btuning_parts": "On"}

    flags = dict(tuning_choice.condition_flags)
    selected_installs: list[FOMODFileInstall] = list(tuning_choice.files)

    # Step 1: tuning parts (should be hidden with empty flags, visible when btuning_parts == "On")
    step1 = fomod_cfg.steps[1]
    assert step1.name == "tuning parts"
    assert not is_step_visible(step1, {})
    assert is_step_visible(step1, flags)

    # Select yellow color preset
    colour_group = step1.groups[0]
    yellow_plugin = next(p for p in colour_group.plugins if "p11_yellow" in p.name)
    selected_installs.extend(yellow_plugin.files)

    # Select rear parachutes
    rear_group = step1.groups[1]
    parachutes_plugin = next(p for p in rear_group.plugins if "parachutes" in p.name)
    selected_installs.extend(parachutes_plugin.files)

    # Select tires lettering
    tires_group = step1.groups[2]
    tires_plugin = next(p for p in tires_group.plugins if "lettering" in p.name)
    selected_installs.extend(tires_plugin.files)

    # Select wh10 wheels
    wheels_group = step1.groups[3]
    wheels_plugin = next(p for p in wheels_group.plugins if "wh10" in p.name)
    selected_installs.extend(wheels_plugin.files)

    # Apply selected installation
    deployed = apply_fomod_installation(staging, selected_installs)
    assert len(deployed) >= 5

    # Check that staged directory now contains target layout & no fomod folder
    assert not (staging / "fomod").exists()
    assert (staging / "bin" / "core_base.bin").is_file()
    assert (staging / "bin" / "core_base.bin").read_bytes() == b"BASE_BINARY_DATA"
    assert (staging / "textures" / "yellow.bin").is_file()
    assert (staging / "textures" / "yellow.bin").read_bytes() == b"YELLOW_TEXTURE_BYTES"
    assert (staging / "models" / "parachutes.bin").is_file()
    assert (staging / "textures" / "lettering.bin").is_file()
    assert (staging / "models" / "wh10.bin").is_file()
    assert (staging / "scripts" / "main.lua").is_file()
    assert (staging / "config" / "settings.yaml").is_file()

    # Unselected options are not deployed
    assert not (staging / "textures" / "blue.bin").exists()
    assert not (staging / "bin" / "stock.bin").exists()

    # Metadata cached for future reconfiguration
    assert (staging / ".dmm_fomod" / "ModuleConfig.xml").is_file()


def test_has_unconfigured_fomod_distinguishes_raw_wrapped_cached_and_info_only(
    tmp_path: Path,
) -> None:
    from dunamodmanager.core.fomod import has_unconfigured_fomod

    raw = tmp_path / "raw"
    (raw / "FOMOD").mkdir(parents=True)
    (raw / "FOMOD" / "moduleconfig.xml").write_text("<config/>", encoding="utf-8")
    assert has_unconfigured_fomod(raw) is True

    wrapped = tmp_path / "wrapped"
    (wrapped / "OuterWrapper" / "fomod").mkdir(parents=True)
    (wrapped / "OuterWrapper" / "fomod" / "ModuleConfig.xml").write_text(
        "<config/>", encoding="utf-8"
    )
    assert has_unconfigured_fomod(wrapped) is True

    configured = tmp_path / "configured"
    (configured / ".dmm_fomod").mkdir(parents=True)
    (configured / ".dmm_fomod" / "ModuleConfig.xml").write_text("<config/>", encoding="utf-8")
    assert has_unconfigured_fomod(configured) is False

    info_only = tmp_path / "info_only"
    (info_only / "fomod").mkdir(parents=True)
    (info_only / "fomod" / "info.xml").write_text("<fomod/>", encoding="utf-8")
    assert has_unconfigured_fomod(info_only) is False

    macosx_only = tmp_path / "macosx_only"
    (macosx_only / "__MACOSX" / "fomod").mkdir(parents=True)
    (macosx_only / "__MACOSX" / "fomod" / "ModuleConfig.xml").write_text(
        "<config/>", encoding="utf-8"
    )
    assert has_unconfigured_fomod(macosx_only) is False


def test_stage_mod_skips_unconfigured_fomod_and_macos_resource_forks(tmp_path: Path) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule
    from dunamodmanager.core.staging import stage_mod

    game_root = tmp_path / "game"
    game_root.mkdir()
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_root,
        deployment_rules=[
            DeploymentRule(pattern="**/*.pkg", strategy="hardlink", fallback="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
    )

    # Unconfigured FOMOD must not deploy any option files even with a recursive rule
    unconfigured = (
        tmp_path / "staging" / "test_game" / "Unconfigured_00000000-0000-4000-8000-000000000201"
    )
    (unconfigured / "fomod").mkdir(parents=True)
    (unconfigured / "fomod" / "ModuleConfig.xml").write_text("<config/>", encoding="utf-8")
    (unconfigured / "00 Main").mkdir(parents=True)
    (unconfigured / "00 Main" / "option.pkg").write_bytes(b"opt")
    assert stage_mod(unconfigured, game_root, plugin=plugin) == []
    assert not (game_root / "00 Main" / "option.pkg").exists()

    # Metadata-only fomod/info.xml without ModuleConfig.xml deploys normally
    metadata_only = (
        tmp_path / "staging" / "test_game" / "InfoOnly_00000000-0000-4000-8000-000000000202"
    )
    (metadata_only / "fomod").mkdir(parents=True)
    (metadata_only / "fomod" / "info.xml").write_text("<fomod/>", encoding="utf-8")
    (metadata_only / "Pack").mkdir(parents=True)
    (metadata_only / "Pack" / "item.pkg").write_bytes(b"item")
    assert stage_mod(metadata_only, game_root, plugin=plugin) == [game_root / "Pack" / "item.pkg"]

    # __MACOSX directories and ._ AppleDouble files are skipped even without explicit ignore rules
    mac_mod = tmp_path / "staging" / "test_game" / "MacJunk_00000000-0000-4000-8000-000000000203"
    (mac_mod / "__MACOSX" / "Pack").mkdir(parents=True)
    (mac_mod / "__MACOSX" / "Pack" / "._asset.pkg").write_bytes(b"junk")
    (mac_mod / "Pack").mkdir(parents=True)
    (mac_mod / "Pack" / "._asset.pkg").write_bytes(b"junk")
    (mac_mod / "Pack" / "asset.pkg").write_bytes(b"real")
    assert stage_mod(mac_mod, game_root, plugin=plugin) == [game_root / "Pack" / "asset.pkg"]
    assert not (game_root / "__MACOSX").exists()
    assert not (game_root / "Pack" / "._asset.pkg").exists()


@pytest.mark.parametrize(
    "xml_payload",
    [
        b"<config><moduleName>Truncated",
        b"<config><moduleName>Broken</other></config>",
        (
            b"<config><moduleName>Bad Priority</moduleName><requiredInstallFiles>"
            b'<file source="a" destination="b" priority="" /></requiredInstallFiles></config>'
        ),
        (
            b"<config><moduleName>Alpha Priority</moduleName><requiredInstallFiles>"
            b'<folder source="a" destination="b" priority="high" /></requiredInstallFiles></config>'
        ),
    ],
)
def test_parse_fomod_rejects_malformed_xml_and_invalid_priority(
    tmp_path: Path, xml_payload: bytes
) -> None:
    """Malformed/truncated XML and non-integer priorities fail closed with ValueError."""
    fomod_dir = tmp_path / "fomod"
    fomod_dir.mkdir(parents=True)
    (fomod_dir / "ModuleConfig.xml").write_bytes(xml_payload)

    with pytest.raises(ValueError):
        parse_fomod(tmp_path)
