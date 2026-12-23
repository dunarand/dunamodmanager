import struct
from pathlib import Path

import pytest

from dunamodmanager.core.models.enums import OverrideStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import FrameworkOnboardingConfig, ProxyOverrideRule
from dunamodmanager.core.services.proton.binary_inspector import (
    BinaryFormat,
    inspect_binary_format,
)
from dunamodmanager.core.services.proton.environment import ProtonEnvironmentService
from dunamodmanager.core.services.steam.vdf import SteamVdfService


def _create_synthetic_elf(path: Path) -> Path:
    # 0x7F 'E' 'L' 'F' followed by 64-bit ELF identification
    data = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 56
    path.write_bytes(data)
    return path


def _create_synthetic_pe(path: Path, is_managed: bool, is_64bit: bool = True) -> Path:
    # DOS Header
    e_lfanew = 0x80
    dos_header = bytearray(b"MZ" + b"\x00" * 58)
    dos_header += struct.pack("<I", e_lfanew)
    dos_header += b"\x00" * (e_lfanew - len(dos_header))

    # PE Signature
    pe_sig = b"PE\x00\x00"

    # COFF File Header: 20 bytes
    machine = 0x8664 if is_64bit else 0x14C
    size_of_opt = 240 if is_64bit else 224
    coff_header = struct.pack("<HHIIIHH", machine, 1, 0, 0, 0, size_of_opt, 0x2000)

    # Optional Header
    magic = 0x20B if is_64bit else 0x10B
    num_rva = 16

    if is_64bit:
        # 112 bytes before data directories
        opt_standard = struct.pack("<H", magic) + b"\x00" * 106
        opt_standard += struct.pack("<I", num_rva)
    else:
        # 96 bytes before data directories
        opt_standard = struct.pack("<H", magic) + b"\x00" * 90
        opt_standard += struct.pack("<I", num_rva)

    # 14 data directories (8 bytes each = 112 bytes)
    data_dirs = b"\x00" * (14 * 8)

    # Entry 14 (COM_DESCRIPTOR)
    if is_managed:
        com_entry = struct.pack("<II", 0x2000, 0x48)
    else:
        com_entry = struct.pack("<II", 0, 0)

    # Entry 15 (Reserved)
    reserved_entry = struct.pack("<II", 0, 0)

    full_pe = (
        dos_header + pe_sig + coff_header + opt_standard + data_dirs + com_entry + reserved_entry
    )
    path.write_bytes(bytes(full_pe))
    return path


def test_inspect_binary_format_elf(tmp_path: Path) -> None:
    elf_file = _create_synthetic_elf(tmp_path / "game.x86_64")
    assert inspect_binary_format(elf_file) == BinaryFormat.ELF


def test_inspect_binary_format_pe_managed_cil(tmp_path: Path) -> None:
    # 64-bit Managed CIL .dll (e.g. C# BepInEx mod)
    managed_64 = _create_synthetic_pe(tmp_path / "ModPlugin.dll", is_managed=True, is_64bit=True)
    assert inspect_binary_format(managed_64) == BinaryFormat.PE_MANAGED_CIL

    # 32-bit Managed CIL .dll
    managed_32 = _create_synthetic_pe(tmp_path / "ModPlugin32.dll", is_managed=True, is_64bit=False)
    assert inspect_binary_format(managed_32) == BinaryFormat.PE_MANAGED_CIL


def test_inspect_binary_format_pe_native_windows(tmp_path: Path) -> None:
    # 64-bit Unmanaged native Windows .dll (e.g. winhttp.dll / ASI loader)
    native_win = _create_synthetic_pe(tmp_path / "winhttp.dll", is_managed=False, is_64bit=True)
    assert inspect_binary_format(native_win) == BinaryFormat.PE_NATIVE_WINDOWS


def test_inspect_binary_format_unknown_and_missing(tmp_path: Path) -> None:
    missing_file = tmp_path / "non_existent.bin"
    assert inspect_binary_format(missing_file) == BinaryFormat.UNKNOWN

    text_file = tmp_path / "readme.txt"
    text_file.write_text("Hello World", encoding="utf-8")
    assert inspect_binary_format(text_file) == BinaryFormat.UNKNOWN


def test_steam_vdf_wrapper_methods() -> None:
    vdf = SteamVdfService(steam_roots=[])

    # 1. has_wrapper_in_launch_options
    assert not vdf.has_wrapper_in_launch_options(None, "run_bepinex.sh")
    assert not vdf.has_wrapper_in_launch_options("", "run_bepinex.sh")
    assert not vdf.has_wrapper_in_launch_options("gamemoderun %command%", "run_bepinex.sh")
    assert vdf.has_wrapper_in_launch_options("./run_bepinex.sh %command%", "run_bepinex.sh")
    assert vdf.has_wrapper_in_launch_options(
        "gamemoderun ./run_bepinex.sh %command%", "run_bepinex.sh"
    )

    # 2. merge_wrapper_launch_options
    assert vdf.merge_wrapper_launch_options(None) == "./run_bepinex.sh %command%"
    assert vdf.merge_wrapper_launch_options("") == "./run_bepinex.sh %command%"
    assert (
        vdf.merge_wrapper_launch_options("gamemoderun %command%")
        == "gamemoderun ./run_bepinex.sh %command%"
    )
    # Already contains wrapper -> idempotent
    assert (
        vdf.merge_wrapper_launch_options("gamemoderun ./run_bepinex.sh %command%")
        == "gamemoderun ./run_bepinex.sh %command%"
    )


def test_linux_framework_onboarding_and_executable_check(tmp_path: Path) -> None:
    game_dir = tmp_path / "TestNativeGame"
    game_dir.mkdir(parents=True)

    # Create native Linux executable
    _create_synthetic_elf(game_dir / "TestNativeGame")

    # Create Linux BepInEx loader and core
    loader_path = game_dir / "run_bepinex.sh"
    loader_path.write_text("#!/bin/sh\nexec %command%", encoding="utf-8")
    # Explicitly remove executable bits
    loader_path.chmod(0o644)

    (game_dir / "BepInEx" / "core").mkdir(parents=True)
    _create_synthetic_pe(game_dir / "BepInEx" / "core" / "BepInEx.dll", is_managed=True)

    # Create plugin
    plugin = BaseGamePlugin(
        game_id="Test Native Game",
        domain_name="test_native_game",
        display_name="Test Native Game",
        deployment_root=game_dir,
        exe_names=["TestNativeGame.exe", "TestNativeGame"],
        steam_app_id="1030300",
        proxy_overrides=[
            ProxyOverrideRule(
                id="bepinex",
                name="BepInEx",
                target_dll="winhttp",
                override_type="native,builtin",
                probe_patterns=["run_bepinex.sh", "BepInEx/core/BepInEx.dll"],
            )
        ],
        framework_onboarding=FrameworkOnboardingConfig(
            enabled=True,
            rule_id="bepinex",
            title="BepInEx Setup",
            description="Linux BepInEx",
        ),
    )

    env_svc = ProtonEnvironmentService(vdf_service=SteamVdfService(steam_roots=[]))

    # Evaluate onboarding
    ev = env_svc.evaluate_framework_onboarding(plugin)
    assert ev is not None
    assert ev.is_linux_native is True
    assert ev.all_probes_present is True
    assert ev.linux_loader_executable is False  # 0o644
    assert ev.status == OverrideStatus.MISSING  # Steam launch options not configured
    assert ev.merged_launch_options == "./run_bepinex.sh %command%"

    # Ensure executable
    assert env_svc.ensure_loader_executable(plugin) is True
    assert loader_path.stat().st_mode & 0o777 == 0o744
    ev_updated = env_svc.evaluate_framework_onboarding(plugin)
    assert ev_updated is not None
    assert ev_updated.linux_loader_executable is True


def test_onboarding_permission_action_checks_only_selected_wrapper(tmp_path: Path) -> None:
    game = tmp_path / "game"
    game.mkdir()
    outside = tmp_path / "outside.sh"
    selected = game / "start_game_bepinex.sh"
    for path in (outside, selected):
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o600)
    (game / "run_bepinex.sh").symlink_to(outside)
    plugin = BaseGamePlugin("test_game", "test_game", "Test Game", deployment_root=game)
    service = ProtonEnvironmentService()

    assert service.ensure_loader_executable(plugin, selected.name)
    assert selected.stat().st_mode & 0o777 == 0o700
    with pytest.raises(PermissionError):
        service.ensure_loader_executable(plugin, "run_bepinex.sh")
    assert outside.stat().st_mode & 0o777 == 0o600
    assert outside.read_text() == "#!/bin/sh\nexit 0\n"


def test_evaluate_native_mod_compatibility_flags_unmanaged_dlls(tmp_path: Path) -> None:
    game_dir = tmp_path / "TestNativeGame"
    game_dir.mkdir(parents=True)
    _create_synthetic_elf(game_dir / "TestNativeGame")

    plugins_dir = game_dir / "BepInEx" / "plugins"
    plugins_dir.mkdir(parents=True)

    # 1. Managed C# mod (compatible)
    _create_synthetic_pe(plugins_dir / "MyNiceMod.dll", is_managed=True)

    # 2. Unmanaged native Windows C++ DLL (incompatible on Linux ELF)
    _create_synthetic_pe(plugins_dir / "WindowsOnlyNativeHook.dll", is_managed=False)

    plugin = BaseGamePlugin(
        game_id="Test Native Game",
        domain_name="test_native_game",
        display_name="Test Native Game",
        deployment_root=game_dir,
        exe_names=["TestNativeGame"],
    )

    env_svc = ProtonEnvironmentService(vdf_service=SteamVdfService(steam_roots=[]))

    offending = env_svc.evaluate_native_mod_compatibility(plugin)
    assert len(offending) == 1
    assert "WindowsOnlyNativeHook.dll" in offending[0]


def test_linux_framework_onboarding_detects_start_game_bepinex_wrapper(tmp_path: Path) -> None:
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)

    _create_synthetic_elf(game_dir / "test_game")

    loader_path = game_dir / "start_game_bepinex.sh"
    loader_path.write_text("#!/bin/sh\nexec %command%", encoding="utf-8")
    loader_path.chmod(0o755)

    (game_dir / "BepInEx" / "core").mkdir(parents=True)
    _create_synthetic_pe(game_dir / "BepInEx" / "core" / "BepInEx.dll", is_managed=True)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        exe_names=["test_game.exe", "test_game"],
        steam_app_id="999999",
        proxy_overrides=[
            ProxyOverrideRule(
                id="bepinex",
                name="BepInEx",
                target_dll="winhttp",
                override_type="native,builtin",
                probe_patterns=["start_game_bepinex.sh", "BepInEx/core/BepInEx.dll"],
            )
        ],
        framework_onboarding=FrameworkOnboardingConfig(
            enabled=True,
            rule_id="bepinex",
            title="BepInEx Setup",
            description="Linux BepInEx",
        ),
    )

    env_svc = ProtonEnvironmentService(vdf_service=SteamVdfService(steam_roots=[]))

    ev = env_svc.evaluate_framework_onboarding(plugin)
    assert ev is not None
    assert ev.is_linux_native is True
    assert ev.linux_wrapper_name == "start_game_bepinex.sh"
    assert ev.merged_launch_options == "./start_game_bepinex.sh %command%"
    assert ev.status == OverrideStatus.MISSING


def test_linux_framework_onboarding_detects_nested_staged_wrapper_and_handles_absent_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)
    _create_synthetic_elf(game_dir / "test_game")

    staging_root = tmp_path / "staging"
    staging_root.mkdir(parents=True)
    monkeypatch.setattr(
        "dunamodmanager.core.services.proton.environment.config.get_game_staging_dir",
        lambda _gid: staging_root,
    )

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        exe_names=["test_game.exe", "test_game"],
        steam_app_id="999999",
        proxy_overrides=[
            ProxyOverrideRule(
                id="bepinex",
                name="BepInEx",
                target_dll="winhttp",
                override_type="native,builtin",
                probe_patterns=["winhttp.dll", "BepInEx/core/BepInEx.dll"],
            )
        ],
        framework_onboarding=FrameworkOnboardingConfig(
            enabled=True,
            rule_id="bepinex",
            title="BepInEx Setup",
            description="Linux BepInEx",
        ),
    )

    env_svc = ProtonEnvironmentService(vdf_service=SteamVdfService(steam_roots=[]))

    # 1. Before framework is downloaded/staged, wrapper is unknown (no wrong default)
    ev_before = env_svc.evaluate_framework_onboarding(plugin)
    assert ev_before is not None
    assert ev_before.is_linux_native is True
    assert ev_before.linux_wrapper_name == ""
    assert ev_before.merged_launch_options == ""
    assert ev_before.status == OverrideStatus.MISSING

    # 2. Once staged inside a single-level wrapper folder, start_game_bepinex.sh is detected
    nested_pack = staging_root / "framework_mod" / "FrameworkPack_TestGame"
    nested_pack.mkdir(parents=True)
    (nested_pack / "start_game_bepinex.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    ev_staged = env_svc.evaluate_framework_onboarding(plugin)
    assert ev_staged is not None
    assert ev_staged.linux_wrapper_name == "start_game_bepinex.sh"
    assert ev_staged.merged_launch_options == "./start_game_bepinex.sh %command%"


def test_steam_vdf_get_launch_options_stops_at_most_recent_account_with_app(
    tmp_path: Path,
) -> None:
    import os

    steam_root = tmp_path / "Steam"
    user_empty = steam_root / "userdata" / "111" / "config"
    user_configured = steam_root / "userdata" / "222" / "config"
    user_empty.mkdir(parents=True)
    user_configured.mkdir(parents=True)

    empty_vdf = user_empty / "localconfig.vdf"
    empty_vdf.write_text(
        '"UserLocalConfigStore" { "Software" { "Valve" { "Steam" { "apps" { '
        '"999999" { "LastPlayed" "0" } } } } } }',
        encoding="utf-8",
    )
    configured_vdf = user_configured / "localconfig.vdf"
    configured_vdf.write_text(
        '"UserLocalConfigStore" { "Software" { "Valve" { "Steam" { "apps" { '
        '"999999" { "LaunchOptions" "./start_game_bepinex.sh %command%" } } } } } }',
        encoding="utf-8",
    )
    # Make the empty account newer so it is inspected first and prevents cross-account leakage
    os.utime(configured_vdf, (1000, 1000))
    os.utime(empty_vdf, (2000, 2000))

    vdf = SteamVdfService(steam_roots=[steam_root])
    assert vdf.get_launch_options("999999") is None
