import argparse
import json
import os
import re
import subprocess
from pathlib import Path


SECRET_FORMATS = {
    "ASAAS_API_KEY": r"\$aact_hmlg_[A-Za-z0-9]+",
    "ASAAS_WEBHOOK_TOKEN": r"[a-f0-9]{64}",
    "BRIEFING_ARCHITECT_TOKEN": r"[a-f0-9]{64}",
}
FINANCE_SECRET_FORMATS = {"URBANA_FINANCE_TOKEN": r"[a-f0-9]{64}"}
HANDOFF_MAIL_SECRET_FORMATS = {"URBANA_HML_SMTP_APP_PASSWORD": r"[A-Za-z]{16}"}
WHATSAPP_SECRET_FORMATS = {
    "WHATSAPP_ACCESS_TOKEN": r"EAA[A-Za-z0-9]{20,}",
    "WHATSAPP_PHONE_NUMBER_ID": r"[0-9]{8,20}",
    "WHATSAPP_VERIFY_TOKEN": r"[a-f0-9]{64}",
    "WHATSAPP_APP_SECRET": r"[a-f0-9]{32}",
}


def read_bitwarden(executable, args, env):
    result = subprocess.run([executable, *args], env=env, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError("O Bitwarden recusou a operação. Verifique o token e o acesso ao projeto.")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise RuntimeError("O Bitwarden retornou uma resposta inválida.") from None


def load_secrets(executable, token_file, project_name, *, openrouter=False):
    token = token_file.read_text().strip()
    if not token or any(char.isspace() for char in token):
        raise RuntimeError("O arquivo deve conter um único token de máquina do Bitwarden.")
    environment = os.environ | {"BWS_ACCESS_TOKEN": token}
    projects = read_bitwarden(executable, ["project", "list"], environment)
    matching_projects = [project for project in projects if project["name"] == project_name]
    if len(matching_projects) != 1:
        raise RuntimeError("O token deve listar exatamente um projeto com o nome informado.")
    project = matching_projects[0]["id"]
    secrets = read_bitwarden(executable, ["secret", "list", project], environment)
    formats = SECRET_FORMATS | ({"OPENROUTER_API_KEY": r"sk-or-[A-Za-z0-9_-]+"} if openrouter else {})
    values = select_secrets(secrets, project, formats)
    finance = select_optional_secrets(secrets, project, FINANCE_SECRET_FORMATS)
    if finance and finance["URBANA_FINANCE_TOKEN"] in values.values():
        raise RuntimeError("A revisão fiscal exige uma credencial exclusiva.")
    values.update(finance)
    try:
        values |= select_optional_secrets(secrets, project, HANDOFF_MAIL_SECRET_FORMATS)
    except RuntimeError as error:
        # O apply com o aviso ligado exige a credencial. Com o aviso desligado, o QA pode seguir.
        print(f"Aviso de atendimento: {error}", flush=True)
    whatsapp = select_optional_secrets(secrets, project, WHATSAPP_SECRET_FORMATS)
    if whatsapp:
        values |= whatsapp
    else:
        print("WhatsApp: credenciais ausentes no Bitwarden; canal desligado neste apply.", flush=True)
    return values


def select_secrets(secrets, project, formats):
    values = {}
    for name, pattern in formats.items():
        matches = [item for item in secrets if item["key"] == name and item["projectId"] == project]
        if len(matches) != 1 or not re.fullmatch(pattern, matches[0]["value"]):
            raise RuntimeError(f"O projeto deve conter um único {name} com formato válido.")
        values[name] = matches[0]["value"]
    return values


def select_optional_secrets(secrets, project, formats):
    present = [name for name in formats
               if any(item["key"] == name and item["projectId"] == project for item in secrets)]
    if not present:
        return {}
    if len(present) != len(formats):
        missing = sorted(set(formats) - set(present))
        raise RuntimeError("O projeto deve conter as quatro credenciais do WhatsApp ou nenhuma; faltam: "
                           + ", ".join(missing))
    return select_secrets(secrets, project, formats)


def main():
    parser = argparse.ArgumentParser(description="Opera a homologação do Asaas com segredos do Bitwarden.")
    parser.add_argument("action", choices=("apply", "pause", "resume"))
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--token-file", type=Path, help="Obrigatório para apply.")
    parser.add_argument("--project", default="urbana-connect-hml")
    parser.add_argument("--bws", default="bws")
    parser.add_argument("--ansible", default="ansible-playbook")
    parser.add_argument("--openrouter", action="store_true", help="Carrega a chave do modelo no apply.")
    parser.add_argument("--api-image", help="Sobrescreve API_IMAGE no apply, sem gravar segredos.")
    parser.add_argument("--panel-image", help="Sobrescreve PAINEL_IMAGE no apply, sem gravar segredos.")
    parser.add_argument("--operator-ui-image", help="Sobrescreve OPERATOR_UI_IMAGE no apply, sem gravar segredos.")
    parser.add_argument("--extra-compose-file", type=Path,
                        help="Inclui um overlay Compose adicional no apply (por exemplo, bootstrap restrito).")
    parser.add_argument("--hermes-source", type=Path, help="Usa o perfil Hermes da revisão da aplicação.")
    parser.add_argument("--hermes-rollback", action="store_true",
                        help="Usa a imagem reserva aprovada no apply.")
    args = parser.parse_args()
    if args.hermes_rollback and args.action != "apply":
        parser.error("--hermes-rollback requer apply")
    environment = {key: value for key, value in os.environ.items()
                   if key not in (SECRET_FORMATS | HANDOFF_MAIL_SECRET_FORMATS | FINANCE_SECRET_FORMATS) and key != "BWS_ACCESS_TOKEN"}
    if args.action == "apply":
        if args.token_file is None:
            parser.error("apply requer --token-file")
        try:
            environment.update(load_secrets(args.bws, args.token_file, args.project, openrouter=args.openrouter))
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as error:
            raise SystemExit(error) from None
        if args.api_image:
            environment["API_IMAGE"] = args.api_image
        if args.panel_image:
            environment["PAINEL_IMAGE"] = args.panel_image
        if args.operator_ui_image:
            environment["OPERATOR_UI_IMAGE"] = args.operator_ui_image
        if args.extra_compose_file is not None:
            if not args.extra_compose_file.is_file():
                raise SystemExit("O overlay Compose adicional não existe.")
    playbook = Path(__file__).resolve().parents[1] / "operate.yml"
    command = [args.ansible, "-i", str(args.inventory), str(playbook),
               "-e", "hml_asaas_sandbox=true", "-e", "hml_action=" + args.action]
    if args.hermes_source is not None:
        command.extend(["-e", json.dumps({"hml_hermes_source": str(args.hermes_source.resolve())})])
    if args.extra_compose_file is not None:
        command.extend(["-e", json.dumps({"hml_extra_compose_file": str(args.extra_compose_file.resolve())})])
    if args.hermes_rollback:
        command.extend(["-e", "hml_hermes_rollback=true"])
    os.execvpe(args.ansible, command, environment)


if __name__ == "__main__":
    main()
