"""Behavioral and failure-mode unit tests for Proton DLL overrides & Steam VDF services."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    FrameworkOnboardingConfig,
    ProxyOverrideRule,
)
from dunamodmanager.core.services.proton import (
    ProtonEnvironmentService,
    ProtonPrefixRegService,
    ProxyDllDetector,
)
from dunamodmanager.core.services.steam import SteamVdfService


def _make_sample_user_reg(with_overrides: bool = True, with_timestamp: bool = True) -> str:
    header = (
        "[Software\\\\Wine\\\\DllOverrides] 1728394012\n#time=1da8f3c01234567\n"
        if with_timestamp
        else "[Software\\\\Wine\\\\DllOverrides]\n"
    )
    body = '"*d3d11"="native"\n"dxgi"="native,builtin"\n' if with_overrides else ""
    return (
        "WINE REGISTRY Version 2\n"
        ";; All keys relative to \\\\User\\\\S-1-5-21-0-0-0-1000\n\n"
        "[Software\\\\Wine\\\\Direct3D] 1728394000\n"
        '"MaxVersionGL"=dword:00040006\n\n'
        + (header + body + "\n" if with_overrides else "")
        + "[Software\\\\Wine\\\\Fonts] 1728394020\n"
        '"Codepages"="1252,437"\n'
    )


class TestProtonPrefixRegService:
    """Behavioral and fault-injection tests for ProtonPrefixRegService."""

    def test_uninitialized_prefix_detection_and_refusal(self, tmp_path: Path) -> None:
        reg_svc = ProtonPrefixRegService()

        # Non-existent prefix directory
        missing_pfx = tmp_path / "compatdata" / "999999" / "pfx"
        assert not reg_svc.is_prefix_initialized(None)
        assert not reg_svc.is_prefix_initialized(missing_pfx)
        assert reg_svc.get_prefix_state(missing_pfx) == ProtonPrefixState.UNINITIALIZED
        assert reg_svc.get_dll_overrides(missing_pfx) == {}

        # Directory exists, but user.reg does not exist (game never launched)
        missing_pfx.mkdir(parents=True)
        assert not reg_svc.is_prefix_initialized(missing_pfx)
        assert reg_svc.get_prefix_state(missing_pfx) == ProtonPrefixState.UNINITIALIZED

        # Refuses to create a stub user.reg that would corrupt Proton initialization
        assert reg_svc.set_dll_override(missing_pfx, "winhttp", "native,builtin") is False
        assert not (missing_pfx / "user.reg").exists()

    def test_parse_and_update_user_reg_with_wine_timestamps(self, tmp_path: Path) -> None:
        pfx_dir = tmp_path / "pfx"
        pfx_dir.mkdir(parents=True)
        user_reg = pfx_dir / "user.reg"
        user_reg.write_text(
            _make_sample_user_reg(with_overrides=True, with_timestamp=True), encoding="utf-8"
        )

        reg_svc = ProtonPrefixRegService()
        overrides = reg_svc.get_dll_overrides(pfx_dir)
        assert overrides == {
            "d3d11": "native",
            "dxgi": "native,builtin",
        }

        # Add new DLL override
        ok = reg_svc.set_dll_override(pfx_dir, "winhttp.dll", "native,builtin")
        assert ok is True
        assert (pfx_dir / "user.reg.dmm.bak").is_file()

        updated = reg_svc.get_dll_overrides(pfx_dir)
        assert updated["winhttp"] == "native,builtin"
        assert updated["d3d11"] == "native"
        assert updated["dxgi"] == "native,builtin"

        # Verify section timestamp and unrelated sections were preserved
        raw_text = user_reg.read_text(encoding="utf-8")
        assert "[Software\\\\Wine\\\\DllOverrides] 1728394012" in raw_text
        assert "#time=1da8f3c01234567" in raw_text
        assert "[Software\\\\Wine\\\\Direct3D] 1728394000" in raw_text
        assert "[Software\\\\Wine\\\\Fonts] 1728394020" in raw_text

        # Update existing "*d3d11" entry without creating duplicate keys
        ok2 = reg_svc.set_dll_override(pfx_dir, "d3d11", "native,builtin")
        assert ok2 is True
        updated2 = reg_svc.get_dll_overrides(pfx_dir)
        assert updated2["d3d11"] == "native,builtin"
        assert raw_text.count("d3d11") == 1

    def test_append_section_when_dll_overrides_section_missing(self, tmp_path: Path) -> None:
        pfx_dir = tmp_path / "pfx"
        pfx_dir.mkdir(parents=True)
        user_reg = pfx_dir / "user.reg"
        user_reg.write_text(_make_sample_user_reg(with_overrides=False), encoding="utf-8")

        reg_svc = ProtonPrefixRegService()
        assert reg_svc.get_dll_overrides(pfx_dir) == {}

        assert reg_svc.set_dll_override(pfx_dir, "version", "native,builtin") is True
        assert reg_svc.get_dll_overrides(pfx_dir) == {"version": "native,builtin"}

    def test_busy_prefix_blocks_modification(self, tmp_path: Path) -> None:
        pfx_dir = tmp_path / "pfx"
        pfx_dir.mkdir(parents=True)
        user_reg = pfx_dir / "user.reg"
        original = _make_sample_user_reg()
        user_reg.write_text(original, encoding="utf-8")

        reg_svc = ProtonPrefixRegService()
        with patch.object(reg_svc, "is_prefix_busy", return_value=True):
            assert reg_svc.get_prefix_state(pfx_dir) == ProtonPrefixState.BUSY
            assert reg_svc.set_dll_override(pfx_dir, "winhttp", "native,builtin") is False

        assert user_reg.read_text(encoding="utf-8") == original

    def test_atomic_rollback_on_os_error(self, tmp_path: Path) -> None:
        pfx_dir = tmp_path / "pfx"
        pfx_dir.mkdir(parents=True)
        user_reg = pfx_dir / "user.reg"
        original = _make_sample_user_reg()
        user_reg.write_text(original, encoding="utf-8")

        reg_svc = ProtonPrefixRegService()
        with patch("os.replace", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            ok = reg_svc.set_dll_override(pfx_dir, "winhttp", "native,builtin")
            assert ok is False

        # Verify original user.reg is untouched and no .tmp files leaked
        assert user_reg.read_text(encoding="utf-8") == original
        tmp_files = list(pfx_dir.glob("*.tmp"))
        assert len(tmp_files) == 0


class TestSteamVdfService:
    """Behavioral tests for Steam localconfig.vdf parsing and LaunchOptions merging."""

    def test_extract_launch_options_with_escaped_quotes_and_multi_account(
        self, tmp_path: Path
    ) -> None:
        steam_root = tmp_path / "Steam"
        acc_old = steam_root / "userdata" / "111111" / "config"
        acc_new = steam_root / "userdata" / "222222" / "config"
        acc_old.mkdir(parents=True)
        acc_new.mkdir(parents=True)

        vdf_old = acc_old / "localconfig.vdf"
        vdf_old.write_text(
            '"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n'
            '\t\t\t\t"apps"\n\t\t\t\t{\n'
            '\t\t\t\t\t"888888"\n\t\t\t\t\t{\n'
            '\t\t\t\t\t\t"LaunchOptions"\t\t"mangohud %command%"\n'
            "\t\t\t\t\t}\n"
            '\t\t\t\t\t"999999"\n\t\t\t\t\t{\n'
            '\t\t\t\t\t\t"LaunchOptions"\t\t"OLD_OPTION %command%"\n'
            "\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n",
            encoding="utf-8",
        )
        os.utime(vdf_old, (1000, 1000))

        vdf_new = acc_new / "localconfig.vdf"
        vdf_new.write_text(
            '// Valve KeyValues comment\n"UserLocalConfigStore"\n{\n'
            '\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n'
            '\t\t\t\t"apps"\n\t\t\t\t{\n'
            '\t\t\t\t\t"999999"\n\t\t\t\t\t{\n'
            '\t\t\t\t\t\t"LaunchOptions"\t\t'
            '"WINEDLLOVERRIDES=\\"version=n,b;winmm=n,b\\" gamemoderun %command%"\n'
            "\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n",
            encoding="utf-8",
        )
        os.utime(vdf_new, (2000, 2000))

        vdf_svc = SteamVdfService(steam_roots=[steam_root])

        # Most recent account wins for 999999, with inner quotes properly unescaped
        opts_999 = vdf_svc.get_launch_options("999999")
        assert opts_999 == 'WINEDLLOVERRIDES="version=n,b;winmm=n,b" gamemoderun %command%'

        # Falls back to older account if app only exists there
        opts_888 = vdf_svc.get_launch_options(888888)
        assert opts_888 == "mangohud %command%"

        # Non-existent app returns None
        assert vdf_svc.get_launch_options("777777") is None

    def test_parse_env_overrides_variations(self) -> None:
        vdf_svc = SteamVdfService(steam_roots=[])

        # Standard semicolon-delimited
        res1 = vdf_svc.parse_env_overrides_from_launch_options(
            'WINEDLLOVERRIDES="version=n,b;winmm=native,builtin" %command%'
        )
        assert res1 == {"version": "n,b", "winmm": "native,builtin"}

        # Comma-grouped DLLs and unquoted value
        res2 = vdf_svc.parse_env_overrides_from_launch_options(
            "WINEDLLOVERRIDES=dinput8,version.dll=n,b gamemoderun %command%"
        )
        assert res2 == {"dinput8": "n,b", "version": "n,b"}

    def test_merge_launch_options_preserves_wrappers_and_cli_flags(self) -> None:
        vdf_svc = SteamVdfService(steam_roots=[])

        # 1. Empty or None
        assert (
            vdf_svc.merge_launch_options(None, ["winhttp=native,builtin"])
            == 'WINEDLLOVERRIDES="winhttp=n,b" %command%'
        )

        # 2. Existing wrapper with %command%
        assert (
            vdf_svc.merge_launch_options(
                "gamescope -W 2560 -H 1440 -- gamemoderun %command%", ["winhttp=n,b"]
            )
            == 'WINEDLLOVERRIDES="winhttp=n,b" gamescope -W 2560 -H 1440 -- gamemoderun %command%'
        )

        # 3. Trailing game CLI flags WITHOUT %command% (critical Steam compatibility edge case)
        assert (
            vdf_svc.merge_launch_options("-skipStartScreen -nologo", ["version=n,b"])
            == 'WINEDLLOVERRIDES="version=n,b" %command% -skipStartScreen -nologo'
        )

        # 4. Pre-existing WINEDLLOVERRIDES merge + upgrading non-native override
        assert (
            vdf_svc.merge_launch_options(
                'WINEDLLOVERRIDES="version=n,b;winmm=b" gamemoderun %command%',
                ["winmm=n,b", "winhttp=n,b"],
            )
            == 'WINEDLLOVERRIDES="version=n,b;winmm=n,b;winhttp=n,b" gamemoderun %command%'
        )


class TestProxyDllDetectorAndEnvironmentService:
    """Behavioral tests for ProxyDllDetector and ProtonEnvironmentService."""

    def _create_test_plugin(
        self,
        dep_root: Path | None,
        with_onboarding: bool = False,
        launch_method: str = "steam",
    ) -> BaseGamePlugin:
        rules = [
            ProxyOverrideRule(
                id="loader_alpha",
                name="Loader Alpha",
                target_dll="version",
                override_type="native,builtin",
                probe_patterns=["bin/x64/version.dll"],
            ),
            ProxyOverrideRule(
                id="framework_beta",
                name="Framework Beta",
                target_dll="winhttp",
                override_type="native,builtin",
                probe_patterns=["FrameworkBeta/core/Beta.Core.dll", "winhttp.dll"],
            ),
        ]
        onboarding = (
            FrameworkOnboardingConfig(
                enabled=True,
                rule_id="framework_beta",
                title="Framework Beta Setup",
                description="Requires Framework Beta and winhttp override.",
            )
            if with_onboarding
            else FrameworkOnboardingConfig(enabled=False)
        )
        return BaseGamePlugin(
            game_id="Test Game",
            domain_name="test_game",
            display_name="Test Game",
            deployment_root=dep_root,
            exe_names=["TestGame.exe", "bin/x64/TestGame.exe", "TestGame.x86_64"],
            steam_app_id="999999",
            launch_method=launch_method,
            proxy_overrides=rules,
            framework_onboarding=onboarding,
        )

    def test_detect_installed_binary_platform(self, tmp_path: Path) -> None:
        env_svc = ProtonEnvironmentService(
            vdf_service=SteamVdfService(steam_roots=[]),
            reg_service=ProtonPrefixRegService(),
        )

        # 1. Unconfigured or missing directory -> 'unknown'
        missing_root = tmp_path / "non_existent"
        plugin_missing = self._create_test_plugin(missing_root)
        assert env_svc.detect_installed_binary_platform(plugin_missing) == "unknown"

        # 2. Windows executable present -> 'windows'
        win_root = tmp_path / "game_win"
        win_root.mkdir(parents=True)
        (win_root / "TestGame.exe").write_text("PE", encoding="utf-8")
        plugin_win = self._create_test_plugin(win_root)
        assert env_svc.detect_installed_binary_platform(plugin_win) == "windows"

        # 3. Native Linux executable present (and no .exe) -> 'linux'
        linux_root = tmp_path / "game_linux"
        linux_root.mkdir(parents=True)
        (linux_root / "TestGame.x86_64").write_text("ELF", encoding="utf-8")
        plugin_linux = self._create_test_plugin(linux_root)
        assert env_svc.detect_installed_binary_platform(plugin_linux) == "linux"

        # 4. Unix loader wrapper present (and no .exe) -> 'linux'
        loader_root = tmp_path / "game_loader"
        loader_root.mkdir(parents=True)
        (loader_root / "run_bepinex.sh").write_text("#!/bin/sh", encoding="utf-8")
        plugin_loader = self._create_test_plugin(loader_root)
        assert env_svc.detect_installed_binary_platform(plugin_loader) == "linux"

    def test_linux_native_game_builds_produce_zero_false_positives(self, tmp_path: Path) -> None:
        dep_root = tmp_path / "game_native"
        dep_root.mkdir(parents=True)
        # Native Linux ELF binary instead of TestGame.exe
        (dep_root / "TestGame.x86_64").write_text("ELF", encoding="utf-8")
        (dep_root / "winhttp.dll").write_text("dummy", encoding="utf-8")

        # Stale/leftover Proton prefix on disk from Steam pre-allocation
        pfx_dir = tmp_path / "compatdata" / "999999" / "pfx"
        pfx_dir.mkdir(parents=True)
        (pfx_dir / "user.reg").write_text(
            _make_sample_user_reg(with_overrides=False), encoding="utf-8"
        )

        plugin = self._create_test_plugin(dep_root, with_onboarding=True)
        env_svc = ProtonEnvironmentService(
            vdf_service=SteamVdfService(steam_roots=[]),
            reg_service=ProtonPrefixRegService(),
        )

        # Neither with prefix_dir=None nor with leftover prefix_dir on disk should Proton apply
        assert env_svc.is_proton_environment_applicable(plugin, prefix_dir=None) is False
        assert env_svc.is_proton_environment_applicable(plugin, prefix_dir=pfx_dir) is False
        assert env_svc.evaluate_game_overrides(plugin, prefix_dir=pfx_dir) == []
        assert env_svc.evaluate_framework_onboarding(plugin, prefix_dir=pfx_dir) is None

        # Explicit launch_method="native" also suppresses Proton checks even if .exe exists
        (dep_root / "TestGame.exe").write_text("PE", encoding="utf-8")
        native_plugin = self._create_test_plugin(
            dep_root, with_onboarding=True, launch_method="native"
        )
        assert env_svc.is_proton_environment_applicable(native_plugin) is False

    def test_unix_doorstop_probe_disambiguation(self, tmp_path: Path) -> None:
        detector = ProxyDllDetector()
        rule = ProxyOverrideRule(
            id="framework_beta",
            name="Framework Beta",
            target_dll="winhttp",
            probe_patterns=["FrameworkBeta/core/Beta.Core.dll", "winhttp.dll"],
        )

        dep_root = tmp_path / "game_doorstop"
        (dep_root / "FrameworkBeta" / "core").mkdir(parents=True)
        (dep_root / "FrameworkBeta" / "core" / "Beta.Core.dll").write_text("DLL", encoding="utf-8")
        (dep_root / "run_bepinex.sh").write_text("#!/bin/sh", encoding="utf-8")

        # 1. When Unix loader files exist and winhttp.dll is absent, Windows proxy rule is inactive
        is_active, matched = detector.is_rule_deployed(rule, deployment_root=dep_root)
        assert is_active is False
        assert matched == []

        # 2. When winhttp.dll is added (Windows deployment), rule becomes active
        (dep_root / "winhttp.dll").write_text("DLL", encoding="utf-8")
        is_active2, matched2 = detector.is_rule_deployed(rule, deployment_root=dep_root)
        assert is_active2 is True
        assert "FrameworkBeta/core/Beta.Core.dll" in matched2
        assert "winhttp.dll" in matched2

    def test_hybrid_game_zero_false_positives_until_proxy_dll_deployed(
        self, tmp_path: Path
    ) -> None:
        dep_root = tmp_path / "game_proton"
        (dep_root / "bin" / "x64").mkdir(parents=True)
        (dep_root / "bin" / "x64" / "TestGame.exe").write_text("PE", encoding="utf-8")

        pfx_dir = tmp_path / "compatdata" / "999999" / "pfx"
        pfx_dir.mkdir(parents=True)
        (pfx_dir / "user.reg").write_text(
            _make_sample_user_reg(with_overrides=False), encoding="utf-8"
        )

        plugin = self._create_test_plugin(dep_root, with_onboarding=False)
        env_svc = ProtonEnvironmentService(
            vdf_service=SteamVdfService(steam_roots=[]),
            reg_service=ProtonPrefixRegService(),
        )

        # 1. Vanilla install (no version.dll or winhttp.dll deployed) -> 0 results
        assert env_svc.evaluate_game_overrides(plugin, prefix_dir=pfx_dir) == []

        # 2. Deploy version.dll (with mixed case directory/filename to test case-insensitive probe)
        (dep_root / "bin" / "x64" / "Version.DLL").write_text("DLL", encoding="utf-8")
        results = env_svc.evaluate_game_overrides(plugin, prefix_dir=pfx_dir)
        assert len(results) == 1
        res = results[0]
        assert res.rule.id == "loader_alpha"
        assert res.status == OverrideStatus.MISSING
        assert res.prefix_state == ProtonPrefixState.READY
        assert res.can_apply_to_prefix is True
        assert res.matched_files == ["bin/x64/Version.DLL"]
        assert res.merged_launch_options == 'WINEDLLOVERRIDES="version=n,b" %command%'

        # 3. Apply override to Proton prefix -> status flips to SATISFIED_PREFIX
        assert env_svc.apply_prefix_override(plugin, "version", prefix_dir=pfx_dir) is True
        results_after = env_svc.evaluate_game_overrides(plugin, prefix_dir=pfx_dir)
        assert len(results_after) == 1
        assert results_after[0].status == OverrideStatus.SATISFIED_PREFIX
        assert results_after[0].is_satisfied is True

    def test_framework_onboarding_uninitialized_prefix_and_full_probe_completion(
        self, tmp_path: Path
    ) -> None:
        dep_root = tmp_path / "game_framework"
        dep_root.mkdir(parents=True)
        (dep_root / "TestGame.exe").write_text("PE", encoding="utf-8")

        uninit_pfx = tmp_path / "compatdata" / "999999" / "pfx"
        plugin = self._create_test_plugin(dep_root, with_onboarding=True)

        mock_registry = MagicMock()
        mock_registry.find_plugin.return_value = plugin

        env_svc = ProtonEnvironmentService(
            vdf_service=SteamVdfService(steam_roots=[]),
            reg_service=ProtonPrefixRegService(),
            registry=mock_registry,
        )

        # Before game is ever launched: prefix is UNINITIALIZED, framework files not installed
        eval_res = env_svc.evaluate_framework_onboarding(plugin, prefix_dir=uninit_pfx)
        assert eval_res is not None
        assert eval_res.rule.id == "framework_beta"
        assert eval_res.status == OverrideStatus.MISSING
        assert eval_res.prefix_state == ProtonPrefixState.UNINITIALIZED
        assert eval_res.can_apply_to_prefix is False
        assert eval_res.all_probes_present is False

        # Deploying all framework probe files sets all_probes_present=True
        (dep_root / "FrameworkBeta" / "core").mkdir(parents=True)
        (dep_root / "FrameworkBeta" / "core" / "Beta.Core.dll").write_text("DLL", encoding="utf-8")
        (dep_root / "winhttp.dll").write_text("DLL", encoding="utf-8")

        eval_res2 = env_svc.evaluate_framework_onboarding(plugin, prefix_dir=uninit_pfx)
        assert eval_res2 is not None
        assert eval_res2.all_probes_present is True

        # Persistence of dismissal and ignored DLL overrides via sparse plugin registry
        assert env_svc.is_framework_onboarding_dismissed("test_game") is False
        env_svc.dismiss_framework_onboarding("test_game", True)
        assert plugin.dismissed_framework_onboarding is True
        mock_registry.save_plugin.assert_called_with(plugin)

        env_svc.ignore_dll_override("test_game", "winhttp.dll", True)
        assert env_svc.is_dll_override_ignored("test_game", "winhttp") is True
        eval_res3 = env_svc.evaluate_framework_onboarding(plugin, prefix_dir=uninit_pfx)
        assert eval_res3 is not None
        assert eval_res3.status == OverrideStatus.IGNORED
        assert eval_res3.is_satisfied is True

    def test_detector_with_per_mod_deployment_manifest(self) -> None:
        detector = ProxyDllDetector()
        rule = ProxyOverrideRule(
            id="loader_alpha",
            name="Loader Alpha",
            target_dll="version",
            probe_patterns=["bin/x64/version.dll"],
        )
        manifest = DeploymentManifest(
            mod_uid="6dcf3a00-ca67-5330-b45d-a0288305979e",
            file_name="loader.zip",
            deployed_files=[DeploymentRecord(rel_path="bin/x64/version.dll", strategy="hardlink")],
        )
        is_active, matched = detector.is_rule_deployed(rule, manifest=manifest)
        assert is_active is True
        assert matched == ["bin/x64/version.dll"]

    def test_user_reg_rejects_empty_and_utf16_and_preserves_latin1_bytes(
        self, tmp_path: Path
    ) -> None:
        reg_svc = ProtonPrefixRegService()

        empty_pfx = tmp_path / "empty_pfx"
        empty_pfx.mkdir()
        (empty_pfx / "user.reg").write_bytes(b"")
        assert reg_svc.get_prefix_state(empty_pfx) == ProtonPrefixState.UNINITIALIZED
        assert reg_svc.set_dll_override(empty_pfx, "winhttp", "native,builtin") is False
        assert (empty_pfx / "user.reg").read_bytes() == b""

        utf16_pfx = tmp_path / "utf16_pfx"
        utf16_pfx.mkdir()
        utf16_bytes = ("WINE REGISTRY Version 2\n").encode("utf-16")
        (utf16_pfx / "user.reg").write_bytes(utf16_bytes)
        assert reg_svc.set_dll_override(utf16_pfx, "winhttp", "native,builtin") is False
        assert (utf16_pfx / "user.reg").read_bytes() == utf16_bytes

        latin_pfx = tmp_path / "latin_pfx"
        latin_pfx.mkdir()
        latin_line = b'"UserDir"="C:\\\\Users\\\\Ren\xe9\\\\Caf\xe9"\n'
        raw = (
            b"WINE REGISTRY Version 2\n\n"
            b"[Software\\\\UserApp] 1728394000\n"
            + latin_line
            + b"\n[Software\\\\Wine\\\\DllOverrides] 1728394012\n"
            b'"dxgi"="native,builtin"\n'
        )
        (latin_pfx / "user.reg").write_bytes(raw)
        with patch.object(reg_svc, "is_prefix_busy", return_value=False):
            assert reg_svc.set_dll_override(latin_pfx, "winhttp", "native,builtin") is True
        updated = (latin_pfx / "user.reg").read_bytes()
        assert latin_line in updated
        assert b"\xef\xbf\xbd" not in updated
        assert reg_svc.get_dll_overrides(latin_pfx)["winhttp"] == "native,builtin"

    def test_user_reg_handles_typed_commented_and_star_prefixed_entries_without_duplication(
        self, tmp_path: Path
    ) -> None:
        pfx = tmp_path / "pfx"
        pfx.mkdir()
        (pfx / "user.reg").write_text(
            "WINE REGISTRY Version 2\n\n"
            "[Software\\\\Wine\\\\DllOverrides] 1728394012\n"
            '"*winhttp"="builtin"\n'
            '"version"=str(2):"native,builtin"\n'
            '"dinput8"="native,builtin" ; trailing comment\n',
            encoding="utf-8",
        )
        reg_svc = ProtonPrefixRegService()
        assert reg_svc.get_dll_overrides(pfx) == {
            "winhttp": "builtin",
            "version": "native,builtin",
            "dinput8": "native,builtin",
        }
        with patch.object(reg_svc, "is_prefix_busy", return_value=False):
            assert reg_svc.set_dll_override(pfx, "winhttp", "native,builtin") is True
            assert reg_svc.set_dll_override(pfx, "version", "native") is True
            assert reg_svc.set_dll_override(pfx, "dinput8", "native") is True
        text = (pfx / "user.reg").read_text(encoding="utf-8")
        assert '"*winhttp"="native,builtin"' in text
        assert '"version"=str(2):"native"' in text
        assert '"dinput8"="native" ; trailing comment' in text
        assert text.count("winhttp") == 1
        assert text.count("version") == 1
        assert text.count("dinput8") == 1

    def test_user_reg_rejects_syntax_injection_characters(self, tmp_path: Path) -> None:
        pfx = tmp_path / "pfx"
        pfx.mkdir()
        original = _make_sample_user_reg()
        (pfx / "user.reg").write_text(original, encoding="utf-8")
        reg_svc = ProtonPrefixRegService()
        with patch.object(reg_svc, "is_prefix_busy", return_value=False):
            assert (
                reg_svc.set_dll_override(pfx, "winhttp", 'native"\n[Software\\\\Injected]\n"x"="y')
                is False
            )
            assert reg_svc.set_dll_override(pfx, 'bad"name', "native") is False
            assert reg_svc.set_dll_override(pfx, "winhttp", "native;evil") is False
        assert (pfx / "user.reg").read_text(encoding="utf-8") == original

    def test_busy_prefix_handles_symlinked_wineprefix_and_ignores_sibling_id(
        self, tmp_path: Path
    ) -> None:
        import subprocess
        import sys

        real_compat = tmp_path / "real" / "compatdata"
        pfx_123 = real_compat / "123" / "pfx"
        pfx_123.mkdir(parents=True)
        (pfx_123 / "user.reg").write_text(_make_sample_user_reg(), encoding="utf-8")
        pfx_1230 = real_compat / "1230" / "pfx"
        pfx_1230.mkdir(parents=True)
        (pfx_1230 / "user.reg").write_text(_make_sample_user_reg(), encoding="utf-8")
        sym_compat = tmp_path / "steam_symlink"
        sym_compat.symlink_to(real_compat)

        reg_svc = ProtonPrefixRegService()
        child_env = {
            **os.environ,
            "WINEPREFIX": str(sym_compat / "123" / "pfx"),
            "STEAM_COMPAT_DATA_PATH": str(sym_compat / "123"),
        }
        proc_sym = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            env=child_env,
        )
        try:
            assert reg_svc.is_prefix_busy(pfx_123) is True
            assert reg_svc.set_dll_override(pfx_123, "winhttp", "native,builtin") is False
        finally:
            if proc_sym.stdin:
                proc_sym.stdin.close()
            proc_sym.wait(timeout=5)

        sibling_env = {
            **os.environ,
            "STEAM_COMPAT_DATA_PATH": str(real_compat / "1230"),
        }
        sibling_env.pop("WINEPREFIX", None)
        proc_sib = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            env=sibling_env,
        )
        try:
            assert reg_svc.is_prefix_busy(pfx_123) is False
            assert reg_svc.is_prefix_busy(pfx_1230) is True
        finally:
            if proc_sib.stdin:
                proc_sib.stdin.close()
            proc_sib.wait(timeout=5)

    def test_concurrent_set_dll_override_serializes_without_losing_updates(
        self, tmp_path: Path
    ) -> None:
        import threading
        from concurrent.futures import ThreadPoolExecutor

        pfx = tmp_path / "pfx"
        pfx.mkdir()
        (pfx / "user.reg").write_text(_make_sample_user_reg(), encoding="utf-8")
        svc_a = ProtonPrefixRegService()
        svc_b = ProtonPrefixRegService()
        barrier = threading.Barrier(2)

        def write_one(svc: ProtonPrefixRegService, dll: str) -> bool:
            with patch.object(svc, "is_prefix_busy", return_value=False):
                barrier.wait(timeout=5)
                return svc.set_dll_override(pfx, dll, "native,builtin")

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(write_one, svc_a, "winhttp")
            f2 = pool.submit(write_one, svc_b, "version")
            assert f1.result(timeout=5) is True
            assert f2.result(timeout=5) is True

        overrides = svc_a.get_dll_overrides(pfx)
        assert overrides["winhttp"] == "native,builtin"
        assert overrides["version"] == "native,builtin"
        assert overrides["dxgi"] == "native,builtin"

    def test_set_dll_override_preserves_symlink_target_and_file_mode(self, tmp_path: Path) -> None:
        pfx = tmp_path / "pfx"
        pfx.mkdir()
        shared = tmp_path / "shared_user.reg"
        shared.write_text(_make_sample_user_reg(), encoding="utf-8")
        os.chmod(shared, 0o644)
        user_reg = pfx / "user.reg"
        user_reg.symlink_to(shared)

        reg_svc = ProtonPrefixRegService()
        with patch.object(reg_svc, "is_prefix_busy", return_value=False):
            assert reg_svc.set_dll_override(pfx, "winhttp", "native,builtin") is True

        assert user_reg.is_symlink()
        assert user_reg.resolve() == shared.resolve()
        assert (shared.stat().st_mode & 0o777) == 0o644
        assert reg_svc.get_dll_overrides(pfx)["winhttp"] == "native,builtin"

    def test_set_dll_override_failed_write_preserves_prior_backup_generation(
        self, tmp_path: Path
    ) -> None:
        pfx = tmp_path / "pfx"
        pfx.mkdir()
        user_reg = pfx / "user.reg"
        original = _make_sample_user_reg()
        user_reg.write_text(original, encoding="utf-8")
        backup = pfx / "user.reg.dmm.bak"
        backup.write_text("OLDER_BACKUP_GEN_0\n", encoding="utf-8")

        reg_svc = ProtonPrefixRegService()
        with (
            patch.object(reg_svc, "is_prefix_busy", return_value=False),
            patch(
                "dunamodmanager.core.services.proton.registry.os.replace",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
        ):
            assert reg_svc.set_dll_override(pfx, "winhttp", "native,builtin") is False

        assert user_reg.read_text(encoding="utf-8") == original
        assert backup.read_text(encoding="utf-8") == "OLDER_BACKUP_GEN_0\n"
        assert list(pfx.glob("*.tmp")) == []

        # Verify abrupt child exit before target publication leaves backup untouched and reconciles
        crash_script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "from dunamodmanager.core.services.proton import ProtonPrefixRegService\n"
            "svc = ProtonPrefixRegService()\n"
            "with (\n"
            "    patch.object(svc, 'is_prefix_busy', return_value=False),\n"
            "    patch(\n"
            "        'dunamodmanager.core.services.proton.registry.os.replace',\n"
            "        side_effect=lambda *_: os._exit(23),\n"
            "    ),\n"
            "):\n"
            "    svc.set_dll_override(Path(sys.argv[1]), 'version', 'native,builtin')\n"
        )
        child = subprocess.run(
            [sys.executable, "-c", crash_script, str(pfx)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert child.returncode == 23, child.stderr
        assert user_reg.read_text(encoding="utf-8") == original
        assert backup.read_text(encoding="utf-8") == "OLDER_BACKUP_GEN_0\n"
        with patch.object(reg_svc, "is_prefix_busy", return_value=False):
            assert reg_svc.set_dll_override(pfx, "version", "native,builtin") is True
        assert reg_svc.get_dll_overrides(pfx)["version"] == "native,builtin"

    def test_steam_vdf_stops_cross_account_leak_and_ignores_unrelated_apps_sections(
        self, tmp_path: Path
    ) -> None:
        steam_root = tmp_path / "Steam"
        acc_new = steam_root / "userdata" / "1001" / "config"
        acc_old = steam_root / "userdata" / "2002" / "config"
        acc_new.mkdir(parents=True)
        acc_old.mkdir(parents=True)

        vdf_new = acc_new / "localconfig.vdf"
        vdf_new.write_text(
            'UserLocalConfigStore { Broadcast { apps { 555 { LaunchOptions "WRONG" } } } '
            'Software { Valve { Steam { apps { 555 { LaunchOptions "" } } } } } }',
            encoding="utf-8",
        )
        vdf_old = acc_old / "localconfig.vdf"
        vdf_old.write_text(
            '"UserLocalConfigStore" { "Software" { "Valve" { "Steam" { "apps" { '
            '"555" { "LaunchOptions" "STEAM_COMPAT_DATA_PATH=\\"/other\\" %command%" } '
            "} } } } }",
            encoding="utf-8",
        )
        os.utime(vdf_old, (1000, 1000))
        os.utime(vdf_new, (2000, 2000))

        svc = SteamVdfService(steam_roots=[steam_root])
        assert svc.get_launch_options("555") == ""

        # Latin-1 byte preserved instead of replaced with U+FFFD
        latin_vdf = acc_new / "localconfig.vdf"
        latin_vdf.write_bytes(
            b'UserLocalConfigStore { Software { Valve { Steam { apps { 556 { LaunchOptions "'
            b'DIR=\\"/caf\xe9\\" %command%" } } } } } }'
        )
        opts = svc.get_launch_options("556")
        assert opts is not None
        assert "\ufffd" not in opts
        assert "caf\xe9" in opts

    def test_steam_vdf_merge_launch_options_shell_safe_and_wrapper_order(self) -> None:
        svc = SteamVdfService(steam_roots=[])
        assert (
            svc.merge_launch_options('MY_WINEDLLOVERRIDES="foo=b" %command%', ["winhttp=n,b"])
            == 'WINEDLLOVERRIDES="winhttp=n,b" MY_WINEDLLOVERRIDES="foo=b" %command%'
        )
        assert (
            svc.merge_launch_options(
                'WINEDLLOVERRIDES="dinput8=n,b" WINEDLLOVERRIDES="winhttp=b" %command%',
                ["winhttp=n,b"],
            )
            == 'WINEDLLOVERRIDES="dinput8=n,b;winhttp=n,b" %command%'
        )
        assert (
            svc.merge_launch_options('%command% --arg WINEDLLOVERRIDES="foo=b"', ["winhttp=n,b"])
            == 'WINEDLLOVERRIDES="winhttp=n,b" %command% --arg WINEDLLOVERRIDES="foo=b"'
        )
        assert (
            svc.merge_launch_options('PROTON_LOG_DIR="/my logs/game" -dx11', ["winhttp=n,b"])
            == 'WINEDLLOVERRIDES="winhttp=n,b" PROTON_LOG_DIR="/my logs/game" %command% -dx11'
        )
        assert (
            svc.merge_launch_options("gamemoderun -skipintro", ["winhttp=n,b"])
            == 'WINEDLLOVERRIDES="winhttp=n,b" gamemoderun %command% -skipintro'
        )
        merged_escaped = svc.merge_launch_options(
            r'WINEDLLOVERRIDES="foo=bar\\baz;dinput8=n,b" %command%', ["winhttp=n,b"]
        )
        assert r"foo=bar\\baz" in merged_escaped
        assert "winhttp=n,b" in merged_escaped
        assert (
            svc.merge_wrapper_launch_options("-skipintro -vulkan", "./run_bepinex.sh %command%")
            == "./run_bepinex.sh %command% -skipintro -vulkan"
        )

    def test_evaluate_game_overrides_reports_steam_conflict_as_missing(
        self, tmp_path: Path
    ) -> None:
        dep_root = tmp_path / "game"
        (dep_root / "bin" / "x64").mkdir(parents=True)
        (dep_root / "bin" / "x64" / "TestGame.exe").write_bytes(b"MZ")
        (dep_root / "winhttp.dll").write_bytes(b"MZ")
        pfx = tmp_path / "pfx"
        pfx.mkdir()
        (pfx / "user.reg").write_text(
            "WINE REGISTRY Version 2\n\n"
            "[Software\\\\Wine\\\\DllOverrides]\n"
            '"winhttp"="native,builtin"\n',
            encoding="utf-8",
        )
        vdf = MagicMock()
        vdf.get_launch_options.return_value = 'WINEDLLOVERRIDES="winhttp=b" %command%'
        vdf.parse_env_overrides_from_launch_options.return_value = {"winhttp": "b"}
        vdf.merge_launch_options.return_value = 'WINEDLLOVERRIDES="winhttp=n,b" %command%'

        plugin = self._create_test_plugin(dep_root)
        env_svc = ProtonEnvironmentService(vdf_service=vdf, reg_service=ProtonPrefixRegService())
        results = env_svc.evaluate_game_overrides(plugin, prefix_dir=pfx)
        assert len(results) == 1
        assert results[0].status == OverrideStatus.MISSING
        assert results[0].is_satisfied is False
        assert results[0].steam_override_value == "b"

    def test_detect_platform_ignores_broken_exe_symlink_and_glob_probe_is_case_insensitive(
        self, tmp_path: Path
    ) -> None:
        dep_root = tmp_path / "game"
        dep_root.mkdir()
        (dep_root / "TestGame.x86_64").write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 56)
        (dep_root / "TestGame.exe").symlink_to(tmp_path / "missing_target.exe")
        (dep_root / "bin").mkdir()
        (dep_root / "bin" / "VERSION.DLL").write_bytes(b"MZ")

        plugin = self._create_test_plugin(dep_root)
        env_svc = ProtonEnvironmentService(
            vdf_service=SteamVdfService(steam_roots=[]),
            reg_service=ProtonPrefixRegService(),
        )
        assert env_svc.detect_installed_binary_platform(plugin) == "linux"

        detector = ProxyDllDetector()
        rule = ProxyOverrideRule(
            id="glob_rule",
            name="Glob Rule",
            target_dll="version",
            probe_patterns=["**/version.dll"],
        )
        active, matched = detector.is_rule_deployed(rule, deployment_root=dep_root)
        assert active is True
        assert matched == ["bin/VERSION.DLL"]
        assert detector.are_all_probes_present(rule, dep_root) is True
