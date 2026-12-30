import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
HML = REPO / "hml"
BASE_COMPOSE = HML / "compose.yaml"
ASAAS_COMPOSE = HML / "asaas" / "compose.asaas.yaml"
STACK_ENV_EXAMPLE = HML / "stack.env.example"
CLOSED_FLAGS = {
    "HERMES_POC_ENABLED": "false",
    "PAYMENTS_POC_API_ENABLED": "false",
    "BRIEFING_POC_FIXTURES_ENABLED": "false",
    "OPERATOR_PANEL_ENABLED": "false",
    "OPERATOR_PANEL_API_TOKEN": "",
    "OPERATOR_LEGACY_RECONCILIATION_ENABLED": "false",
    "OPERATOR_LEGACY_RECONCILIATION_TOKEN": "",
}


def minimal_env(home, docker_config):
    return {
        "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
        "HOME": str(home),
        "DOCKER_CONFIG": str(docker_config),
        "DOCKER_CLI_HINTS": "false",
    }


def synthetic_env():
    return {
        "MONGO_IMAGE": "mongo@sha256:" + "1" * 64,
        "API_IMAGE": "urbana-connect@sha256:" + "2" * 64,
        "PAINEL_IMAGE": "urbana-connect-painel@sha256:" + "3" * 64,
        "HERMES_IMAGE": "hermes@sha256:" + "4" * 64,
        "PROXY_IMAGE": "squid@sha256:" + "5" * 64,
        "ASAAS_WEBHOOK_IMAGE": "caddy@sha256:" + "6" * 64,
        "OPERATOR_UI_IMAGE": "urbana-site@sha256:" + "7" * 64,
        "HML_API_PORT": "18082",
        "HML_ORIGIN": "https://app-hml.urbanadobrasil.com",
        "HERMES_API_SERVER_KEY": "fixture",
        "HERMES_INTERNAL_TOOL_TOKEN": "fixture",
        "HERMES_POC_API_TOKEN": "fixture",
        "HERMES_MODEL": "fixture",
        "PRIVATE_LINK_CODE_SECRET": "fixture",
        "OPENROUTER_API_KEY": "fixture",
        "BRIEFING_ARCHITECT_TOKEN": "c" * 64,
        "WHATSAPP_PHONE_NUMBER_ID": "0000000000",
        "PANEL_HOST": "painel.urbanadobrasil.com",
    }


class CanaisHomologacaoComposeTest(unittest.TestCase):
    def render(self, **overrides):
        env = synthetic_env()
        env.update(overrides)
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            docker_config = workspace / "docker"
            docker_config.mkdir(mode=0o700)
            env_file = workspace / "stack.env"
            env_file.write_text(
                "".join(f"{key}={value}\n" for key, value in env.items()),
                encoding="utf-8",
            )
            env_file.chmod(0o600)
            command = [
                "docker", "compose",
                "--project-name", "canal-142-test",
                "--project-directory", str(HML),
                "--file", str(BASE_COMPOSE),
                "--file", str(ASAAS_COMPOSE),
                "--env-file", str(env_file),
                "config", "--format", "json",
            ]
            # Nunca herdar o ambiente do shell: segredos ou flags reais não
            # podem influenciar o render nem aparecer em mensagens de erro.
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=60,
                env=minimal_env(workspace, docker_config),
            )
        if result.returncode:
            raise RuntimeError(f"Compose config falhou com código {result.returncode}.")
        return json.loads(result.stdout)

    def assert_env_value(self, environment, key, expected):
        if environment.get(key) != expected:
            self.fail(f"{key} divergente do contrato do modo canal.")

    def assert_closed_mode(self, api_env, channel_enabled):
        self.assert_env_value(api_env, "HERMES_CHANNEL_ENABLED", channel_enabled)
        for key, value in CLOSED_FLAGS.items():
            self.assert_env_value(api_env, key, value)
        self.assert_env_value(api_env, "OPERATOR_IDENTITY_ENABLED", "true")
        self.assert_env_value(api_env, "URBANA_FINANCE_TOKEN", "")

    def test_default_overlay_enables_channel_with_simulator_and_legacy_panel_closed(self):
        rendered = self.render()
        api_env = rendered["services"]["api"]["environment"]
        self.assert_closed_mode(api_env, "true")

    def test_explicit_true_keeps_channel_enabled_and_closed_modes(self):
        rendered = self.render(HERMES_CHANNEL_ENABLED="true")
        api_env = rendered["services"]["api"]["environment"]
        self.assert_closed_mode(api_env, "true")

    def test_reversion_from_private_stack_env_only_disables_channel(self):
        rendered = self.render(HERMES_CHANNEL_ENABLED="false")
        api_env = rendered["services"]["api"]["environment"]
        self.assert_closed_mode(api_env, "false")

    def test_parent_shell_secrets_and_flags_do_not_affect_render(self):
        with mock.patch.dict(os.environ, {
                "URBANA_FINANCE_TOKEN": "fixture-channel",
                "HERMES_CHANNEL_ENABLED": "false",
                "HERMES_POC_ENABLED": "true",
                "OPERATOR_PANEL_API_TOKEN": "fixture-panel-token"}):
            rendered = self.render()
        api_env = rendered["services"]["api"]["environment"]
        self.assert_closed_mode(api_env, "true")

    def test_subprocess_with_dummy_shell_env_is_green_and_prints_no_dummy_value(self):
        with tempfile.TemporaryDirectory() as home:
            child_env = minimal_env(home, Path(home) / "docker")
            child_env.update({
                "URBANA_FINANCE_TOKEN": "fixture-channel",
                "HERMES_CHANNEL_ENABLED": "false",
                "HERMES_POC_ENABLED": "true",
            })
            result = subprocess.run(
                [sys.executable, "-B", "-m", "unittest",
                 "test_compose.CanaisHomologacaoComposeTest"
                 ".test_default_overlay_enables_channel_with_simulator_and_legacy_panel_closed",
                 "test_compose.CanaisHomologacaoComposeTest"
                 ".test_explicit_true_keeps_channel_enabled_and_closed_modes",
                 "test_compose.CanaisHomologacaoComposeTest"
                 ".test_reversion_from_private_stack_env_only_disables_channel"],
                cwd=Path(__file__).resolve().parent,
                env=child_env, capture_output=True, text=True, timeout=120,
            )
        if result.returncode:
            self.fail("Subprocesso isolado do teste Compose falhou.")
        combined = result.stdout + result.stderr
        self.assertNotIn("fixture-channel", combined)
        self.assertNotIn("fixture-panel-token", combined)

    def test_stack_template_documents_channel_and_reversion(self):
        template = STACK_ENV_EXAMPLE.read_text(encoding="utf-8")
        self.assertRegex(template, r"(?m)^HERMES_CHANNEL_ENABLED=true$")
        self.assertIn("sem simulador", template)


if __name__ == "__main__":
    unittest.main()
