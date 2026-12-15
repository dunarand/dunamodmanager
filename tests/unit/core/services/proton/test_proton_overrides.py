"""Behavioral and failure-mode unit tests for Proton DLL overrides & Steam VDF services."""

from __future__ import annotations

import errno
import os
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
