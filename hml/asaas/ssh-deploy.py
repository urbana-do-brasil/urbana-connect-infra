#!/usr/bin/env python3
"""Entry point for the single authorized_keys command used by homologação."""

import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen


ROOT = Path.home() / ".local/share/urbana-hml"
APP_URL = "https://github.com/urbana-do-brasil/urbana-connect.git"
IMAGE = "ghcr.io/urbana-do-brasil/urbana-connect"
PANEL_IMAGE = "ghcr.io/urbana-do-brasil/urbana-connect-painel"
HERMES_IMAGE = "ghcr.io/urbana-do-brasil/urbana-hermes-resume"
HERMES_WORKFLOW = ".github/workflows/hermes-hml.yml"
OPERATOR_UI_IMAGE_PATTERN = r"ghcr\.io/urbana-do-brasil/urbana-site@sha256:[0-9a-f]{64}"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def read_operator_ui_image():
    for line in (ROOT / "stack.env").read_text().splitlines():
        line = line.strip()
        if line.startswith("OPERATOR_UI_IMAGE="):
            image = line.split("=", 1)[1].strip().strip("\"'")
            if re.fullmatch(OPERATOR_UI_IMAGE_PATTERN, image):
                return image
            raise RuntimeError("OPERATOR_UI_IMAGE inválido no arquivo de ambiente.")
    raise RuntimeError("OPERATOR_UI_IMAGE ausente no arquivo de ambiente.")


def ensure_image_present(image, env):
    present = subprocess.run(["docker", "image", "inspect", image], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if present.returncode != 0:
        run("docker", "pull", image, env=env)


def resolve_digest(repository, tag, env):
    manifest = run("docker", "buildx", "imagetools", "inspect", f"{repository}:{tag}",
                   "--format", "{{json .Manifest}}", env=env, capture_output=True, text=True)
    digest = json.loads(manifest.stdout)["digest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RuntimeError("O registro retornou um digest inválido.")
    return f"{repository}@{digest}"


def deploy(action, revision, registry_user, registry_token):
    with (ROOT / "deploy.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with TemporaryDirectory(prefix="deploy-", dir=ROOT) as temp:
            work = Path(temp)
            registry = work / "docker"
            registry.mkdir(mode=0o700)
            env = os.environ | {"DOCKER_CONFIG": str(registry), "GIT_TERMINAL_PROMPT": "0"}

            run("git", "fetch", "--no-tags", APP_URL, "+refs/heads/hml:refs/heads/hml",
                cwd=ROOT / "application.git", env=env, stdout=subprocess.DEVNULL)
            run("git", "merge-base", "--is-ancestor", revision, "refs/heads/hml",
                cwd=ROOT / "application.git", env=env)

            run("docker", "login", "ghcr.io", "--username", registry_user,
                "--password-stdin", input=registry_token, env=env, stdout=subprocess.DEVNULL)
            image = resolve_digest(IMAGE, f"hml-{revision}", env)
            panel_image = resolve_digest(PANEL_IMAGE, f"hml-{revision}", env)
            operator_ui_image = read_operator_ui_image()
            if action == "check":
                workflow = run("git", "ls-tree", "--name-only", revision, "--", HERMES_WORKFLOW,
                               cwd=ROOT / "application.git", env=env, capture_output=True, text=True)
                if workflow.stdout.strip() == HERMES_WORKFLOW:
                    for tag in (f"hml-{revision}", f"reserve-for-{revision}"):
                        hermes_image = resolve_digest(HERMES_IMAGE, tag, env)
                        run("docker", "pull", hermes_image, env=env)
                        print(f"QA do Asaas: download do Hermes verificado para {hermes_image}.")
                run(str(ROOT / "ansible-playbook"), "-i", str(ROOT / "inventory.yml"),
                    str(ROOT / "infra/hml/operate.yml"), "--syntax-check",
                    "-e", "hml_action=apply", env=env)
                print(f"SSH, Ansible e GHCR verificados para {image}, {panel_image} e {operator_ui_image}.")
                return

            archive = work / "profile.tar"
            run("git", "archive", "--format=tar", "-o", str(archive), revision,
                "integrations/hermes-agent", cwd=ROOT / "application.git", env=env)
            run("tar", "-xf", str(archive), "-C", temp)
            run("docker", "pull", image, env=env)
            run("docker", "pull", panel_image, env=env)
            ensure_image_present(operator_ui_image, env)
            run(sys.executable, str(ROOT / "infra/hml/asaas/operate.py"),
                "apply", str(ROOT / "inventory.yml"),
                "--token-file", str(ROOT / "bitwarden.token"),
                "--bws", str(ROOT / "bws"), "--ansible", str(ROOT / "ansible-playbook"),
                "--openrouter", "--api-image", image, "--panel-image", panel_image,
                "--operator-ui-image", operator_ui_image,
                "--hermes-source", str(work / "integrations/hermes-agent"), env=env)

            with urlopen("http://127.0.0.1:18082/api/v1/readiness", timeout=10) as result:
                if result.status != 200 or result.read().strip() != b"READY":
                    raise RuntimeError("A API de homologação não confirmou prontidão.")
            state = ROOT / "deployed-image"
            temporary_state = work / "deployed-image"
            temporary_state.write_text(image + "\n" + panel_image + "\n" + operator_ui_image + "\n")
            temporary_state.replace(state)
            print(f"API pronta em {image}; painel legado pronto em {panel_image}; interface pronta em {operator_ui_image}.")


def main():
    os.umask(0o077)
    match = re.fullmatch(r"(check|apply) ([0-9a-f]{40}) ([A-Za-z0-9_-]+(?:\[bot\])?)",
                         os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    if not match:
        raise SystemExit("Operação SSH não autorizada.")
    registry_token = sys.stdin.buffer.readline(512).rstrip(b"\n")
    if not re.fullmatch(rb"[A-Za-z0-9_.-]{20,500}", registry_token):
        raise SystemExit("Credencial temporária do GHCR inválida.")
    try:
        deploy(*match.groups(), registry_token + b"\n")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, RuntimeError) as error:
        raise SystemExit(f"Falha ao operar a homologação ({type(error).__name__}).") from None


if __name__ == "__main__":
    main()
