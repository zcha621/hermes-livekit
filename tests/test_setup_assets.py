import unittest
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class SetupAssetTests(unittest.TestCase):
    def test_runtime_manifest_ships_every_module_and_its_local_imports(self):
        import ast
        files = set((PLUGIN_ROOT / "runtime-files.txt").read_text().splitlines())
        modules = {path.stem: path for path in PLUGIN_ROOT.glob("*.py")}
        self.assertTrue({path.name for path in modules.values()} <= files)
        for name in files:
            self.assertEqual(Path(name).name, name)
            self.assertTrue((PLUGIN_ROOT / name).is_file(), name)
            if name.endswith(".py"):
                for node in ast.walk(ast.parse((PLUGIN_ROOT / name).read_text(encoding="utf-8"))):
                    if isinstance(node, ast.ImportFrom) and node.module in modules:
                        self.assertIn(modules[node.module].name, files)

    def test_setup_checks_runtime_before_touching_live_configuration(self):
        setup = (PLUGIN_ROOT / "Setup-HermesLiveKit.ps1").read_text(encoding="utf-8-sig")
        self.assertLess(setup.index('"check_runtime.py"'), setup.index('$existingEnv = Get-DotEnvValues'))

    def test_double_click_launcher_runs_full_host_setup(self):
        launcher = (PLUGIN_ROOT / "Setup-HermesLiveKit.cmd").read_text(
            encoding="utf-8"
        )

        self.assertIn("Setup-HermesLiveKit.ps1", launcher)
        self.assertIn("-InstallFfmpeg", launcher)
        self.assertIn("-InstallAutoStart", launcher)
        self.assertIn("-RestartGateway", launcher)
        self.assertIn("-ReverseGeocoderUrl", launcher)
        self.assertIn(
            "https://nominatim.openstreetmap.org/reverse", launcher
        )

    def test_setup_never_leaves_discoverable_plugin_backups(self):
        setup = (PLUGIN_ROOT / "Setup-HermesLiveKit.ps1").read_text(
            encoding="utf-8-sig"
        )

        self.assertIn("[System.IO.Path]::GetTempPath()", setup)
        self.assertIn('$_.Name -like "hermes-livekit.backup-*"', setup)
        self.assertNotIn('$targetPlugin.backup-', setup)
        self.assertIn(
            "Remove-Item -LiteralPath $targetPlugin -Recurse -Force", setup
        )

    def test_setup_deletes_legacy_control_bridge_artifacts(self):
        setup = (PLUGIN_ROOT / "Setup-HermesLiveKit.ps1").read_text(
            encoding="utf-8-sig"
        )

        self.assertIn('$_.Name -like "control_bridge.py.retired-*"', setup)
        self.assertNotIn("Move-Item -LiteralPath $bridgePath", setup)

    def test_setup_does_not_force_allow_all_users_on_new_installs(self):
        setup = (PLUGIN_ROOT / "Setup-HermesLiveKit.ps1").read_text(
            encoding="utf-8-sig"
        )

        self.assertIn("[switch]$AllowAllUsers", setup)
        self.assertIn('$allowAllUsersValue = "false"', setup)
        self.assertNotIn(
            'Set-DotEnvValue $envPath "LIVEKIT_ALLOW_ALL_USERS" "true"',
            setup,
        )

    def test_readme_leads_with_one_click_setup(self):
        readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")

        self.assertIn("## One-click setup on Windows", readme)
        self.assertIn("Setup-HermesLiveKit.cmd", readme)

    def test_base_soul_defers_to_the_speakers_personal_profile(self):
        # The base SOUL.md is auto-injected by Hermes into the system prompt.
        # Without an explicit override the model anchors on it (e.g. "MiRA")
        # when asked who it is, and — because the livekit surface may expose
        # file/terminal tools — it may even read SOUL.md off disk and recite
        # the base identity. The repo source of truth must therefore carry an
        # explicit deferral to the per-turn personal profile.
        soul = (PLUGIN_ROOT / "assets" / "SOUL.md").read_text(encoding="utf-8")

        self.assertIn("MiRA", soul)
        self.assertIn("Identity override", soul)
        self.assertIn("SOUL.md", soul)
        self.assertIn("supersedes", soul)

    def test_setup_installs_identity_skill_and_task_capable_tool_surface(self):
        setup = (PLUGIN_ROOT / "Setup-HermesLiveKit.ps1").read_text(
            encoding="utf-8-sig"
        )
        soul = PLUGIN_ROOT / "assets" / "SOUL.md"
        skill = PLUGIN_ROOT / "skills" / "mira-new-zealand-tourism" / "SKILL.md"

        self.assertTrue(soul.is_file())
        self.assertTrue(skill.is_file())
        self.assertIn("[switch]$ReplaceSoul", setup)
        self.assertIn("Install-MiraSoul", setup)
        self.assertIn('Join-Path $sourcePlugin "skills"', setup)
        self.assertIn('Join-Path $sourcePlugin "runtime-files.txt"', setup)
        self.assertIn('foreach ($runtimeFile in $runtimeFiles)', setup)

        configure = (PLUGIN_ROOT / "configure_yaml.py").read_text(encoding="utf-8")
        self.assertIn('"hermes-livekit",', configure)
        self.assertIn('"skills",', configure)
        self.assertIn('"terminal",', configure)
        self.assertIn('"web",', configure)
        self.assertIn('name.strip() != "no_mcp"', configure)
        self.assertIn("plugins doctor --ci", setup)
        self.assertIn('"--hermes-root"', setup)
        self.assertIn("[switch]$ConfigureAuxiliaryModel", setup)
        self.assertIn('"--auxiliary-model"', setup)
        # Itinerary/location/transcript context is served by the
        # hermes-mira-context MCP server, registered when the setup script
        # resolves a python interpreter for services/hermes-mcp.
        self.assertIn("MCP_SERVER_NAME = \"hermes-mira-context\"", configure)
        self.assertIn('"--mcp-python-exe"', setup)
        self.assertIn('"--reverse-geocoder-env"', setup)
        self.assertIn('"services\\hermes-mcp\\.venv\\Scripts\\python.exe"', setup)
        self.assertIn("-m pip install -e $mcpServiceRoot", setup)
        self.assertIn('"infrastructure\\.env.remote"', setup)
        self.assertIn('$AwareDbName = "mira_android_sensors"', setup)
        self.assertIn(
            "plugins enable hermes-livekit --no-allow-tool-override", setup
        )
        self.assertNotIn(
            "config set platforms.livekit.extra.agent_name", setup
        )


if __name__ == "__main__":
    unittest.main()
