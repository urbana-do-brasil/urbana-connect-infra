#!/usr/bin/env python3
"""Ensaia localmente as duas prévias HTTPS privadas do site, isoladas do Connect."""

import argparse
import base64
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
CADDYFILE = ROOT / "Caddyfile.preview"
COMPOSE = ROOT / "compose.preview.yaml"
PREVIEW_ENV_TEMPLATE = ROOT / "preview.env.example"
CADDY_ENV_TEMPLATE = ROOT / "caddy-preview.env.example"
CONNECT_COMPOSE = REPO / "hml" / "compose.yaml"
ASAAS_COMPOSE = REPO / "hml" / "asaas" / "compose.asaas.yaml"

PREVIEW_ENV_KEYS = {
    "SITE_IMAGE", "PREVIEW_A_HOST", "PREVIEW_B_HOST", "PREVIEW_PANEL_HOST",
}
CADDY_ENV_KEYS = {
    "PREVIEW_A_HOST", "PREVIEW_B_HOST", "PREVIEW_A_USER", "PREVIEW_A_AUTH_HASH",
    "PREVIEW_B_USER", "PREVIEW_B_AUTH_HASH",
}
PUBLIC_HOSTS = {
    "www.urbanadobrasil.com", "urbanadobrasil.com", "painel.urbanadobrasil.com",
    "app-hml.urbanadobrasil.com", "asaas-hml.urbanadobrasil.com",
}
HOST_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
HASH_PATTERN = re.compile(r"^\$(?:2[aby]|argon2id)\$[A-Za-z0-9./$_-]{20,}$")
DIGEST_PATTERN = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
USER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


class LocalHTTPSConnection(http.client.HTTPSConnection):
    """Conecta em 127.0.0.1 preservando SNI e Host do endereço de prévia."""

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def run(command, *, check=True, input=None):
    result = subprocess.run(command, capture_output=True, text=True, input=input)
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Falhou: {' '.join(command[:4])}...: {detail}")
    return result.stdout.strip()


def docker(*args, **kwargs):
    return run(["docker", *args], **kwargs)


def compose(project, files, env_file, *args, workdir=None, check=True):
    command = ["docker", "compose", "--project-name", project]
    if workdir is not None:
        command.extend(["--project-directory", str(workdir)])
    if env_file is not None:
        command.extend(["--env-file", str(env_file)])
    for path in files:
        command.extend(["--file", str(path)])
    command.extend(args)
    return run(command, check=check)


def parse_env(path):
    values = {}
    for line_number, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise RuntimeError(f"Linha inválida no ambiente, linha {line_number}.")
        key, value = line.split("=", 1)
        if key in values:
            raise RuntimeError(f"Variável repetida no ambiente: {key}.")
        values[key] = value
    return values


def write_env(path, values):
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    path.chmod(0o600)


def validate_template(path, expected_keys):
    values = parse_env(path)
    if set(values) != expected_keys:
        raise RuntimeError(f"Variáveis inesperadas em {path.name}: {sorted(set(values) ^ expected_keys)}")
    if any(value for value in values.values()):
        raise RuntimeError(f"{path.name} não pode conter valores preenchidos ou segredos.")


def validate_hosts(a_host, b_host, panel_host):
    for label, host in (("A", a_host), ("B", b_host), ("painel", panel_host)):
        if not HOST_PATTERN.fullmatch(host):
            raise RuntimeError(f"Host {label} inválido: {host!r}.")
        if host in PUBLIC_HOSTS:
            raise RuntimeError(f"Host {label} não pode reutilizar um endereço público conhecido: {host}.")
    if len({a_host, b_host, panel_host}) != 3:
        raise RuntimeError("Os dois hosts de prévia e o host reservado de painel precisam ser distintos.")


def validate_preview_env(values):
    if set(values) != PREVIEW_ENV_KEYS:
        raise RuntimeError(f"Ambiente do Compose deve conter apenas {sorted(PREVIEW_ENV_KEYS)}.")
    if not all(values.values()):
        raise RuntimeError("Ambiente do Compose contém variável vazia.")
    if not DIGEST_PATTERN.fullmatch(values["SITE_IMAGE"]):
        raise RuntimeError("SITE_IMAGE precisa ser uma imagem fixada por digest sha256.")
    validate_hosts(values["PREVIEW_A_HOST"], values["PREVIEW_B_HOST"], values["PREVIEW_PANEL_HOST"])


def validate_caddy_env(values, preview_values):
    if set(values) != CADDY_ENV_KEYS:
        raise RuntimeError(f"Ambiente do Caddy deve conter apenas {sorted(CADDY_ENV_KEYS)}.")
    if not all(values.values()):
        raise RuntimeError("Ambiente do Caddy contém variável vazia.")
    if values["PREVIEW_A_HOST"] != preview_values["PREVIEW_A_HOST"]:
        raise RuntimeError("O host A do Caddy difere do ambiente do Compose.")
    if values["PREVIEW_B_HOST"] != preview_values["PREVIEW_B_HOST"]:
        raise RuntimeError("O host B do Caddy difere do ambiente do Compose.")
    for label in ("A", "B"):
        if not USER_PATTERN.fullmatch(values[f"PREVIEW_{label}_USER"]):
            raise RuntimeError(f"Usuário {label} de prévia inválido.")
        if not HASH_PATTERN.fullmatch(values[f"PREVIEW_{label}_AUTH_HASH"]):
            raise RuntimeError(f"Hash de senha {label} inválido; gere com caddy hash-password.")
    if values["PREVIEW_A_USER"] == values["PREVIEW_B_USER"]:
        raise RuntimeError("Os dois endereços precisam de usuários distintos.")
    if values["PREVIEW_A_AUTH_HASH"] == values["PREVIEW_B_AUTH_HASH"]:
        raise RuntimeError("Os dois endereços precisam de hashes de senha distintos.")


def local_image_reference(name):
    try:
        info = json.loads(docker("image", "inspect", name))[0]
    except RuntimeError:
        raise RuntimeError(f"Imagem local ausente: {name}. Carregue-a antes do ensaio; o ensaio não puxa imagens.") from None
    digests = [entry for entry in (info.get("RepoDigests") or []) if DIGEST_PATTERN.fullmatch(entry)]
    if not digests:
        raise RuntimeError(f"Imagem local sem referência de repositório por digest: {name}.")
    reference = sorted(digests)[0]
    resolved = json.loads(docker("image", "inspect", reference))[0]["Id"]
    if resolved != info["Id"]:
        raise RuntimeError(f"Digest divergente para a imagem local {name}.")
    return reference, info["Id"]


def make_password_hash(caddy_reference, password):
    return run(
        ["docker", "run", "--rm", "-i", "--pull", "never", "--network", "none",
         "--entrypoint", "caddy", caddy_reference, "hash-password", "--algorithm", "bcrypt"],
        input=password + "\n",
    )


def python_https_request(port, host, path, ca_file, *, user=None, password=None, extra_headers=None):
    context = ssl.create_default_context(cafile=str(ca_file))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = LocalHTTPSConnection(host, port, context=context, timeout=5)
    headers = {"Host": host, "Accept": "*/*", "Connection": "close"}
    if user is not None:
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    headers.update(extra_headers or {})
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        response_headers = {}
        for key, value in response.getheaders():
            lowered = key.lower()
            response_headers[lowered] = (
                f"{response_headers[lowered]}, {value}" if lowered in response_headers else value
            )
        return response.status, response_headers, body
    finally:
        connection.close()


def expect_https(port, host, path, expected, ca_file, *, user=None, password=None, label=None,
                 contains=None, absent=None, header_checks=None):
    status, headers, body = python_https_request(port, host, path, ca_file, user=user, password=password)
    text = body.decode("utf-8", errors="replace")
    if status != expected:
        raise RuntimeError(f"GET https://{host}{path}: HTTP {status}, esperado {expected}.")
    for key, expected_value in (header_checks or {}).items():
        actual = headers.get(key.lower(), "")
        if expected_value not in actual:
            raise RuntimeError(f"GET https://{host}{path}: cabeçalho {key}={actual!r} não contém {expected_value!r}.")
    for snippet in contains or []:
        if snippet not in text:
            raise RuntimeError(f"GET https://{host}{path}: corpo sem {snippet!r}.")
    for snippet in absent or []:
        if snippet.lower() in text.lower():
            raise RuntimeError(f"GET https://{host}{path}: corpo contém {snippet!r}.")
    suffix = f" ({label})" if label else ""
    print(f"PASS GET https://{host}{path} -> {status}{suffix}", flush=True)


def wait_https_ready(port, host, ca_file, deadline=20):
    end = monotonic() + deadline
    last_error = None
    while monotonic() < end:
        try:
            status, _, _ = python_https_request(port, host, "/robots.txt", ca_file)
            if status == 200:
                return
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            last_error = error
        sleep(0.25)
    raise RuntimeError(f"A prévia HTTPS não ficou pronta: {last_error}")


def inspect_container(container_id):
    return json.loads(docker("inspect", container_id))[0]


def project_containers(project):
    ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={project}").split()
    if not ids:
        return {}
    rows = json.loads(docker("inspect", *ids))
    result = {}
    for row in rows:
        service = (row.get("Config", {}).get("Labels") or {}).get("com.docker.compose.service", row["Name"])
        result[service] = row
    return result


def project_running(project):
    return {name: info for name, info in project_containers(project).items()
            if info.get("State", {}).get("Status") == "running"}


def project_networks(project):
    ids = docker("network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}").split()
    if not ids:
        return {}
    rows = json.loads(docker("network", "inspect", *ids))
    return {row["Name"]: {"id": row["Id"], "internal": row["Internal"], "options": row.get("Options") or {}}
            for row in rows}


def project_volumes(project):
    names = docker("volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}").split()
    if not names:
        return {}
    rows = json.loads(docker("volume", "inspect", *names))
    return {row["Name"]: {"created": row["CreatedAt"], "mountpoint": row["Mountpoint"]} for row in rows}


def assert_unpublished(container_id, label):
    info = inspect_container(container_id)
    bindings = {key: value for key, value in (info.get("HostConfig", {}).get("PortBindings") or {}).items() if value}
    if bindings:
        raise RuntimeError(f"{label} publicou portas no host: {bindings}")
    print(f"PASS {label} sem porta publicada no host", flush=True)


def validate_existing_stack_configs(workspace):
    synthetic = {
        "MONGO_IMAGE": "mongo@sha256:" + "1" * 64,
        "API_IMAGE": "urbana-connect@sha256:" + "2" * 64,
        "PAINEL_IMAGE": "urbana-connect-painel@sha256:" + "3" * 64,
        "HERMES_IMAGE": "hermes@sha256:" + "4" * 64,
        "PROXY_IMAGE": "squid@sha256:" + "5" * 64,
        "ASAAS_WEBHOOK_IMAGE": "caddy@sha256:" + "6" * 64,
        "HML_API_PORT": "18081",
        "HML_ORIGIN": "http://127.0.0.1:18081",
        "HERMES_API_SERVER_KEY": "fixture",
        "HERMES_INTERNAL_TOOL_TOKEN": "fixture",
        "HERMES_POC_API_TOKEN": "fixture",
        "HERMES_MODEL": "fixture",
        "PRIVATE_LINK_CODE_SECRET": "fixture",
        "OPENROUTER_API_KEY": "fixture",
        "OPERATOR_PANEL_API_TOKEN": "fixture",
        "BRIEFING_ARCHITECT_TOKEN": "fixture",
        "WHATSAPP_PHONE_NUMBER_ID": "0000000000",
    }
    env_file = workspace / "synthetic-stack.env"
    write_env(env_file, synthetic)
    for label, files in (
        ("homologação base", [CONNECT_COMPOSE]),
        ("homologação com overlay Asaas", [CONNECT_COMPOSE, ASAAS_COMPOSE]),
    ):
        rendered = json.loads(compose(
            "urbana-config-check", files, env_file, "config", "--format", "json",
            workdir=REPO / "hml",
        ))
        services = rendered["services"]
        if services["mongodb"].get("ports"):
            raise RuntimeError(f"{label}: MongoDB publica portas no host.")
        if set(services["mongodb"].get("networks", {})) != {"data_isolated"}:
            raise RuntimeError(f"{label}: MongoDB deve ficar apenas na rede de dados.")
        data_network = rendered["networks"]["data_isolated"]
        if not data_network.get("internal"):
            raise RuntimeError(f"{label}: rede de dados deveria ser interna.")
        if (data_network.get("driver_opts") or {}).get("com.docker.network.bridge.gateway_mode_ipv4") != "isolated":
            raise RuntimeError(f"{label}: rede de dados sem gateway isolado.")
        published = []
        for name, service in services.items():
            for port in service.get("ports") or []:
                published.append((name, port))
        if not published:
            raise RuntimeError(f"{label}: a API precisa permanecer publicada apenas no loopback.")
        for name, port in published:
            if name != "api" or port.get("host_ip") != "127.0.0.1":
                raise RuntimeError(f"{label}: porta interna exposta: {name} {port}")
            if port.get("target") != 8081 or str(port.get("published")) != "18081":
                raise RuntimeError(f"{label}: publicação inesperada da API: {port}")
        print(f"PASS Compose {label}: MongoDB e portas internas contidos, API só no loopback", flush=True)


class Rehearsal:
    def __init__(self, options):
        self.options = options
        self.caddy_ref = None
        self.caddy_id = None
        self.site_ref = None
        self.site_id = None
        self.mongo_ref = None
        self.mongo_id = None
        self.preview_project = f"urbana-site-preview-rehearsal-{uuid4().hex[:8]}"
        self.connect_project = f"urbana-connect-fixture-{uuid4().hex[:8]}"
        self.edge_name = f"{self.preview_project}-edge"
        self.edge_front_name = f"{self.preview_project}-edge-front"
        self.created = False

    def check_local_docker(self):
        context = docker("context", "show")
        endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith("unix://") or os.environ.get("DOCKER_HOST"):
            raise SystemExit("Use um contexto Docker local por socket Unix com DOCKER_HOST unset.")
        self.caddy_ref, self.caddy_id = local_image_reference(self.options.local_caddy_image)
        self.site_ref, self.site_id = local_image_reference(self.options.local_site_image)
        self.mongo_ref, self.mongo_id = local_image_reference(self.options.local_mongo_image)
        print(f"Caddy local: {self.caddy_ref}", flush=True)
        print(f"Site candidato local: {self.site_ref}", flush=True)
        print(f"Mongo local: {self.mongo_ref}", flush=True)

    def write_fixture_configs(self, workspace):
        self.connect_yaml = workspace / "connect-fixture.yaml"
        api_caddy = workspace / "api.Caddyfile"
        api_caddy.write_text('{\n\tadmin off\n}\n\n:8081 {\n\trespond "connect simulado" 200\n}\n', encoding="utf-8")
        self.connect_yaml.write_text(
            f"""services:
  mongodb:
    image: {self.mongo_ref}
    command: [mongod, --bind_ip_all, --quiet]
    networks: [data_isolated]
    volumes:
      - mongo:/data/db
      - backups:/backup
    healthcheck:
      test: [CMD, mongosh, --quiet, --eval, "quit(db.adminCommand({{ping:1}}).ok ? 0 : 1)"]
      interval: 2s
      timeout: 3s
      retries: 30
  api:
    image: {self.caddy_ref}
    networks: [data_isolated]
    volumes:
      - {api_caddy}:/etc/caddy/Caddyfile:ro
    healthcheck:
      test: [CMD, wget, -q, -O, /dev/null, http://127.0.0.1:8081/]
      interval: 2s
      timeout: 3s
      retries: 20
networks:
  data_isolated:
    internal: true
    driver_opts:
      com.docker.network.bridge.gateway_mode_ipv4: isolated
volumes:
  mongo: {{}}
  backups: {{}}
""",
            encoding="utf-8",
        )

    def validate_configuration(self, workspace, preview_env_file, caddy_env_file, preview_values):
        validate_template(PREVIEW_ENV_TEMPLATE, PREVIEW_ENV_KEYS)
        validate_template(CADDY_ENV_TEMPLATE, CADDY_ENV_KEYS)
        print("PASS arquivos de exemplo sem segredos preenchidos", flush=True)
        validate_preview_env(preview_values)
        caddy_values = parse_env(caddy_env_file)
        validate_caddy_env(caddy_values, preview_values)
        print("PASS ambiente de prévia e Caddy restritos por ambiente", flush=True)
        broken = dict(caddy_values)
        broken.pop("PREVIEW_B_AUTH_HASH")
        try:
            validate_caddy_env(broken, preview_values)
        except RuntimeError:
            print("PASS configuração sem hash de senha é rejeitada", flush=True)
        else:
            raise RuntimeError("A validação aceitou ambiente sem hash de autenticação.")

        copy_caddy = workspace / "Caddyfile.preview"
        shutil.copy2(CADDYFILE, copy_caddy)
        caddy_version = run([
            "docker", "run", "--rm", "--pull", "never", "--network", "none",
            "--entrypoint", "caddy", self.caddy_ref, "version",
        ]).splitlines()[0]
        docker(
            "run", "--rm", "--pull", "never", "--network", "none",
            "-v", f"{workspace}:/etc/caddy:ro", "--env-file", str(caddy_env_file),
            "--entrypoint", "caddy", self.caddy_ref,
            "validate", "--config", "/etc/caddy/Caddyfile.preview", "--adapter", "caddyfile",
        )
        print(f"PASS Caddy validado ({caddy_version})", flush=True)

        rendered = json.loads(compose(
            self.preview_project, [COMPOSE], preview_env_file, "config", "--format", "json",
            workdir=ROOT,
        ))
        if set(rendered.get("services", {})) != {"site-preview"}:
            raise RuntimeError("O Compose de prévia deve declarar somente site-preview.")
        service = rendered["services"]["site-preview"]
        if service.get("image") != self.site_ref:
            raise RuntimeError("A imagem renderizada difere do digest candidato local.")
        if service.get("restart") != "unless-stopped" or service.get("read_only") is not True:
            raise RuntimeError("O serviço de prévia precisa de reinício controlado e raiz somente leitura.")
        if not (0 < float(service["cpus"]) <= 0.5) or not (0 < int(service["mem_limit"]) <= 256 * 1024 * 1024):
            raise RuntimeError("Limites de CPU ou memória ausentes ou acima do esperado.")
        if int(service.get("pids_limit", 0)) <= 0:
            raise RuntimeError("Limite de processos ausente.")
        if "ALL" not in (service.get("cap_drop") or []) or "no-new-privileges:true" not in (service.get("security_opt") or []):
            raise RuntimeError("Endurecimento de capabilities/privilegiação ausente.")
        if not service.get("tmpfs") or service.get("volumes"):
            raise RuntimeError("A prévia deve usar tmpfs limitado e não montar volumes.")
        if service.get("ports") or set((service.get("networks") or {}).keys()) != {"preview_edge"}:
            raise RuntimeError("A prévia não pode publicar portas nem compartilhar outra rede.")
        environment = service.get("environment") or {}
        expected_environment = {
            "NODE_ENV", "NEXT_TELEMETRY_DISABLED", "HOSTNAME", "PORT",
            "URBANA_PUBLIC_HOSTS", "URBANA_PANEL_HOST", "URBANA_PUBLIC_ORIGIN",
        }
        if set(environment) != expected_environment:
            raise RuntimeError(f"Ambiente do site fora do esperado: {sorted(environment)}")
        if environment["URBANA_PUBLIC_HOSTS"] != f"{preview_values['PREVIEW_A_HOST']},{preview_values['PREVIEW_B_HOST']}":
            raise RuntimeError("URBANA_PUBLIC_HOSTS não corresponde aos dois hosts de prévia.")
        if environment["URBANA_PANEL_HOST"] != preview_values["PREVIEW_PANEL_HOST"]:
            raise RuntimeError("URBANA_PANEL_HOST não corresponde ao host reservado.")
        if environment["URBANA_PUBLIC_ORIGIN"] != f"https://{preview_values['PREVIEW_A_HOST']}":
            raise RuntimeError("URBANA_PUBLIC_ORIGIN deveria usar o endereço HTTPS da prévia A.")
        if environment["NEXT_TELEMETRY_DISABLED"] != "1":
            raise RuntimeError("Telemetria do Next precisa ficar desligada na prévia.")
        for key, value in environment.items():
            if re.search(r"TOKEN|SECRET|PASSWORD|KEY|GA4|ANALYTICS|MONGODB|HERMES|ASAAS|WHATSAPP", key, re.I):
                raise RuntimeError(f"Ambiente do site contém variável proibida: {key}")
            if any(secret in value for secret in (caddy_values["PREVIEW_A_AUTH_HASH"], caddy_values["PREVIEW_B_AUTH_HASH"])):
                raise RuntimeError("Hash de autenticação do Caddy vazou para o contêiner do site.")
        network = rendered["networks"]["preview_edge"]
        if network.get("internal") is not True:
            raise RuntimeError("A rede de prévia deveria ser interna.")
        if (network.get("driver_opts") or {}).get("com.docker.network.bridge.gateway_mode_ipv4") != "isolated":
            raise RuntimeError("A rede de prévia precisa de gateway isolado.")
        if not service.get("healthcheck"):
            raise RuntimeError("A prévia deve declarar verificação de saúde.")
        print("PASS Compose da prévia: imagem imutável, limites, ambiente mínimo e rede interna", flush=True)

    def run(self):
        self.check_local_docker()
        with TemporaryDirectory(prefix="urbana-site-preview-") as temporary:
            workspace = Path(temporary)
            workspace.chmod(0o755)
            preview_values = {
                "SITE_IMAGE": self.site_ref,
                "PREVIEW_A_HOST": "preview-a.urbana.test",
                "PREVIEW_B_HOST": "preview-b.urbana.test",
                "PREVIEW_PANEL_HOST": "painel-preview.urbana.test",
            }
            password_a = secrets.token_urlsafe(24)
            password_b = secrets.token_urlsafe(24)
            caddy_values = {
                "PREVIEW_A_HOST": preview_values["PREVIEW_A_HOST"],
                "PREVIEW_B_HOST": preview_values["PREVIEW_B_HOST"],
                "PREVIEW_A_USER": "preview-a",
                "PREVIEW_A_AUTH_HASH": make_password_hash(self.caddy_ref, password_a),
                "PREVIEW_B_USER": "preview-b",
                "PREVIEW_B_AUTH_HASH": make_password_hash(self.caddy_ref, password_b),
            }
            preview_env_file = workspace / "preview.env"
            caddy_env_file = workspace / "caddy-preview.env"
            write_env(preview_env_file, preview_values)
            write_env(caddy_env_file, caddy_values)
            if (preview_env_file.stat().st_mode & 0o777) != 0o600 or (caddy_env_file.stat().st_mode & 0o777) != 0o600:
                raise RuntimeError("Os arquivos de ambiente do ensaio deveriam ser privados.")
            self.write_fixture_configs(workspace)
            self.validate_configuration(workspace, preview_env_file, caddy_env_file, preview_values)
            validate_existing_stack_configs(workspace)

            try:
                self.run_with_docker(workspace, preview_env_file, caddy_env_file, preview_values, password_a, password_b)
            finally:
                self.cleanup(workspace, preview_env_file)

    def run_with_docker(self, workspace, preview_env_file, caddy_env_file, preview_values, password_a, password_b):
        self.created = True
        compose(
            self.connect_project, [self.connect_yaml], None,
            "up", "-d", "--wait", "--wait-timeout", "120", "--pull", "never",
            workdir=workspace,
        )
        compose(
            self.connect_project, [self.connect_yaml], None,
            "exec", "-T", "mongodb", "mongosh", "--quiet", "fixture", "--eval",
            'db.marker.insertOne({_id:"persistencia", value:"ok"}); print(db.marker.findOne({_id:"persistencia"}).value)',
            workdir=workspace,
        )
        compose(
            self.connect_project, [self.connect_yaml], None,
            "exec", "-T", "mongodb", "mongodump", "--quiet", "--archive=/backup/urbana-fixture.archive", "--db=fixture",
            workdir=workspace,
        )
        backup_sha = compose(
            self.connect_project, [self.connect_yaml], None,
            "exec", "-T", "mongodb", "sha256sum", "/backup/urbana-fixture.archive",
            workdir=workspace,
        ).split()[0]
        if len(backup_sha) != 64:
            raise RuntimeError("Backup simulado não foi gravado no volume esperado.")
        print("PASS Connect de teste simulado iniciado com marcador no MongoDB e backup no volume", flush=True)

        connect_containers_before = project_containers(self.connect_project)
        connect_networks_before = project_networks(self.connect_project)
        connect_volumes_before = project_volumes(self.connect_project)
        if set(connect_containers_before) != {"mongodb", "api"} or len(connect_volumes_before) != 2:
            raise RuntimeError("O ambiente Connect simulado não subiu com os serviços e volumes esperados.")
        for service in ("mongodb", "api"):
            info = connect_containers_before[service]
            if info["State"]["Status"] != "running":
                raise RuntimeError(f"Serviço Connect simulado {service} não está em execução.")
        print("PASS Connect de teste simulado: 2 serviços, 2 redes e 2 volumes", flush=True)

        compose(
            self.preview_project, [COMPOSE], preview_env_file,
            "up", "-d", "--wait", "--wait-timeout", "120", "--pull", "never",
            workdir=ROOT,
        )
        preview_containers = project_containers(self.preview_project)
        if set(preview_containers) != {"site-preview"}:
            raise RuntimeError("O projeto de prévia deveria ter exatamente um serviço em execução.")
        site = preview_containers["site-preview"]
        site_cid = site["Id"]
        if site["Image"] != self.site_id:
            raise RuntimeError("O contêiner da prévia não usa a imagem candidata esperada.")
        networks = site["NetworkSettings"]["Networks"]
        if len(networks) != 1:
            raise RuntimeError("O contêiner da prévia deve estar ligado somente à sua rede interna.")
        preview_network_name = next(iter(networks))
        preview_networks = project_networks(self.preview_project)
        if set(preview_networks) != {preview_network_name}:
            raise RuntimeError("Rede inesperada no projeto de prévia.")
        preview_network = preview_networks[preview_network_name]
        if not preview_network["internal"]:
            raise RuntimeError("A rede da prévia não é interna.")
        if preview_network["options"].get("com.docker.network.bridge.gateway_mode_ipv4") != "isolated":
            raise RuntimeError("A rede da prévia não está com gateway isolado.")
        assert_unpublished(site_cid, "site-preview")

        self.start_edge(workspace, caddy_env_file, preview_network_name)
        self.validate_https(password_a, password_b, preview_values, workspace)

        preview_ids_before = {name: info["Id"] for name, info in project_containers(self.preview_project).items()}
        preview_network_id_before = project_networks(self.preview_project)[preview_network_name]["id"]
        compose(
            self.preview_project, [COMPOSE], preview_env_file,
            "up", "-d", "--wait", "--wait-timeout", "120", "--pull", "never",
            workdir=ROOT,
        )
        preview_ids_after = {name: info["Id"] for name, info in project_containers(self.preview_project).items()}
        if preview_ids_after != preview_ids_before or len(preview_ids_after) != 1:
            raise RuntimeError("Reaplicar a prévia duplicou ou recriou serviços.")
        if project_networks(self.preview_project)[preview_network_name]["id"] != preview_network_id_before:
            raise RuntimeError("Reaplicar a prévia perdeu ou recriou a rede.")
        if project_volumes(self.preview_project):
            raise RuntimeError("A prévia não deveria criar volumes persistentes.")
        self.expect_both_hosts_ok(password_a, password_b, preview_values, workspace, "após reaplicar a prévia")
        if project_containers(self.connect_project).keys() != connect_containers_before.keys():
            raise RuntimeError("Reaplicar a prévia alterou o Connect simulado.")
        print("PASS Reaplicar a prévia conserva serviço, rede e Connect intactos", flush=True)

        compose(
            self.connect_project, [self.connect_yaml], None,
            "up", "-d", "--wait", "--wait-timeout", "120", "--pull", "never",
            workdir=workspace,
        )
        self.assert_connect_resources_unchanged(
            connect_containers_before, connect_networks_before, connect_volumes_before, backup_sha,
        )
        print("PASS Reaplicar o Connect de teste não duplica serviços nem perde volumes, redes ou backup", flush=True)

        self.validate_isolation(site_cid, preview_network_name, connect_containers_before["mongodb"])
        self.expect_both_hosts_ok(password_a, password_b, preview_values, workspace, "antes da pausa")

        compose(self.connect_project, [self.connect_yaml], None, "stop", workdir=workspace)
        if project_running(self.connect_project):
            raise RuntimeError("Há contêiner do Connect simulado em execução durante a pausa.")
        if project_volumes(self.connect_project) != connect_volumes_before:
            raise RuntimeError("A pausa alterou os volumes do Connect simulado.")
        if project_networks(self.connect_project) != connect_networks_before:
            raise RuntimeError("A pausa alterou as redes do Connect simulado.")
        self.expect_both_hosts_ok(password_a, password_b, preview_values, workspace, "com Connect pausado")
        compose(
            self.preview_project, [COMPOSE], preview_env_file,
            "up", "-d", "--wait", "--wait-timeout", "120", "--pull", "never",
            workdir=ROOT,
        )
        if project_running(self.connect_project):
            raise RuntimeError("Reaplicar a prévia retomou o Connect pausado.")
        self.expect_both_hosts_ok(password_a, password_b, preview_values, workspace, "com Connect pausado e prévia reaplicada")
        print("PASS Pausa do Connect mantém o site acessível nos dois endereços", flush=True)

        compose(self.connect_project, [self.connect_yaml], None, "start", workdir=workspace)
        self.wait_for_connect(workspace)
        marker = compose(
            self.connect_project, [self.connect_yaml], None,
            "exec", "-T", "mongodb", "mongosh", "--quiet", "fixture", "--eval",
            'print(db.marker.findOne({_id:"persistencia"}).value)',
            workdir=workspace,
        )
        if marker != "ok":
            raise RuntimeError("O marcador do MongoDB não sobreviveu à pausa e retomada.")
        restored_backup = compose(
            self.connect_project, [self.connect_yaml], None,
            "exec", "-T", "mongodb", "sha256sum", "/backup/urbana-fixture.archive",
            workdir=workspace,
        ).split()[0]
        if restored_backup != backup_sha:
            raise RuntimeError("O backup simulado mudou após pausa e retomada.")
        self.assert_connect_resources_unchanged(
            connect_containers_before, connect_networks_before, connect_volumes_before, backup_sha,
        )
        self.expect_both_hosts_ok(password_a, password_b, preview_values, workspace, "após retomar o Connect")
        print("PASS Retomada do Connect preserva dados, backup, redes, volumes e site", flush=True)

    def start_edge(self, workspace, caddy_env_file, preview_network_name):
        wrapper = workspace / "edge.Caddyfile"
        wrapper.write_text(
            "{\n\tadmin off\n\tlocal_certs\n\tauto_https disable_redirects\n}\nimport /etc/caddy/Caddyfile.preview\n",
            encoding="utf-8",
        )
        shutil.copy2(CADDYFILE, workspace / "Caddyfile.preview")
        docker("network", "create", self.edge_front_name)
        docker(
            "create", "--pull", "never", "--name", self.edge_name,
            "--network", self.edge_front_name,
            "--env-file", str(caddy_env_file),
            "--mount", f"type=bind,src={wrapper},dst=/etc/caddy/Caddyfile,readonly",
            "--mount", f"type=bind,src={workspace / 'Caddyfile.preview'},dst=/etc/caddy/Caddyfile.preview,readonly",
            "-p", "127.0.0.1::443",
            self.caddy_ref,
        )
        docker("start", self.edge_name)
        deadline = monotonic() + 10
        edge, bindings = None, []
        while monotonic() < deadline:
            edge = inspect_container(self.edge_name)
            bindings = (edge.get("NetworkSettings", {}).get("Ports") or {}).get("443/tcp") or []
            if edge["State"]["Status"] == "running" and bindings:
                break
            if edge["State"]["Status"] == "exited":
                logs = docker("logs", self.edge_name, check=False)
                raise RuntimeError(f"O proxy local encerrou ao iniciar: {logs}")
            sleep(0.25)
        if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
            logs = docker("logs", self.edge_name, check=False)
            raise RuntimeError(
                f"O proxy local do ensaio precisa escutar somente no loopback: {bindings}; "
                f"estado={edge['State']}; logs={logs}"
            )
        docker("network", "connect", preview_network_name, self.edge_name)
        edge = inspect_container(self.edge_name)
        if set(edge["NetworkSettings"]["Networks"]) != {self.edge_front_name, preview_network_name}:
            raise RuntimeError("O proxy local do ensaio deve ligar-se à borda local e à rede de prévia.")
        port = int(docker("port", self.edge_name, "443/tcp").rsplit(":", 1)[1])
        self.edge_port = port
        print("PASS Proxy local escuta HTTPS somente em 127.0.0.1 e na rede da prévia", flush=True)

    def wait_root_certificate(self, workspace):
        certificate = workspace / "caddy-root.crt"
        deadline = monotonic() + 20
        while monotonic() < deadline:
            result = subprocess.run(
                ["docker", "exec", self.edge_name, "cat", "/data/caddy/pki/authorities/local/root.crt"],
                capture_output=True,
            )
            if result.returncode == 0 and result.stdout:
                certificate.write_bytes(result.stdout)
                return certificate
            sleep(0.25)
        raise RuntimeError("Não foi possível obter o certificado local do Caddy do ensaio.")

    def validate_https(self, password_a, password_b, preview_values, workspace):
        certificate = self.wait_root_certificate(workspace)
        host_a = preview_values["PREVIEW_A_HOST"]
        host_b = preview_values["PREVIEW_B_HOST"]
        wait_https_ready(self.edge_port, host_a, certificate)
        wait_https_ready(self.edge_port, host_b, certificate)

        security_headers = {
            "x-robots-tag": "noindex",
            "cache-control": "private, no-store",
            "content-security-policy": "default-src 'self'",
            "x-frame-options": "DENY",
            "referrer-policy": "no-referrer",
            "x-content-type-options": "nosniff",
        }
        for host in (host_a, host_b):
            expect_https(
                self.edge_port, host, "/", 401, certificate,
                label="sem credencial",
                header_checks={"www-authenticate": "Basic", **security_headers},
            )
            status, headers, body = python_https_request(self.edge_port, host, "/robots.txt", certificate)
            if status != 200 or "Disallow: /" not in body.decode("utf-8", errors="replace"):
                raise RuntimeError(f"robots.txt da prévia {host} não bloqueia indexação.")
            if "noindex" not in headers.get("x-robots-tag", ""):
                raise RuntimeError(f"robots.txt da prévia {host} sem X-Robots-Tag.")
            print(f"PASS GET https://{host}/robots.txt -> 200 (Disallow: /)", flush=True)

        expect_https(
            self.edge_port, host_a, "/", 401, certificate,
            user="preview-a", password=password_b, label="credencial de B em A",
            header_checks={"www-authenticate": "Basic"},
        )
        expect_https(
            self.edge_port, host_b, "/", 401, certificate,
            user="preview-b", password=password_a, label="credencial de A em B",
            header_checks={"www-authenticate": "Basic"},
        )
        expect_https(
            self.edge_port, host_a, "/", 200, certificate,
            user="preview-a", password=password_a,
            contains=["Arquitetura"],
            absent=["google-analytics", "googletagmanager", "Painel Administrativo da Urba"],
            header_checks=security_headers,
        )
        expect_https(
            self.edge_port, host_a, "/healthz", 200, certificate,
            user="preview-a", password=password_a,
            contains=['{"status":"ok"}'],
            header_checks=security_headers,
        )
        expect_https(
            self.edge_port, host_a, "/login", 404, certificate,
            user="preview-a", password=password_a,
            header_checks={"x-robots-tag": "noindex", "cache-control": "private, no-store"},
        )
        expect_https(
            self.edge_port, host_b, "/", 200, certificate,
            user="preview-b", password=password_b,
            contains=["Arquitetura"],
            absent=["google-analytics", "googletagmanager", "Painel Administrativo da Urba"],
            header_checks=security_headers,
        )
        expect_https(
            self.edge_port, host_b, "/healthz", 200, certificate,
            user="preview-b", password=password_b,
            contains=['{"status":"ok"}'],
            header_checks=security_headers,
        )
        print("PASS HTTPS, autenticação distinta por endereço, noindex, no-store e CSP sem medição", flush=True)

    def expect_both_hosts_ok(self, password_a, password_b, preview_values, workspace, label):
        certificate = workspace / "caddy-root.crt"
        for host, user, password in (
            (preview_values["PREVIEW_A_HOST"], "preview-a", password_a),
            (preview_values["PREVIEW_B_HOST"], "preview-b", password_b),
        ):
            status, headers, body = python_https_request(
                self.edge_port, host, "/", certificate, user=user, password=password,
            )
            if status != 200 or b"Arquitetura" not in body:
                raise RuntimeError(f"Site indisponível em https://{host}/ {label}: HTTP {status}.")
            if "noindex" not in headers.get("x-robots-tag", ""):
                raise RuntimeError(f"Resposta sem X-Robots-Tag em {host} {label}.")
        print(f"PASS Site disponível nos dois endereços {label}", flush=True)

    def assert_connect_resources_unchanged(self, containers_before, networks_before, volumes_before, backup_sha):
        containers_after = project_containers(self.connect_project)
        if set(containers_after) != set(containers_before) or len(containers_after) != 2:
            raise RuntimeError("Os serviços do Connect simulado foram duplicados ou removidos.")
        for service in ("mongodb", "api"):
            if containers_after[service]["Id"] != containers_before[service]["Id"]:
                raise RuntimeError(f"O contêiner {service} do Connect simulado foi recriado.")
            if containers_after[service]["State"]["Status"] != "running":
                raise RuntimeError(f"O serviço {service} do Connect simulado não está em execução.")
        if project_networks(self.connect_project) != networks_before:
            raise RuntimeError("As redes do Connect simulado mudaram.")
        if project_volumes(self.connect_project) != volumes_before:
            raise RuntimeError("Os volumes do Connect simulado mudaram.")
        marker = compose(
            self.connect_project, [self.connect_yaml], None,
            "exec", "-T", "mongodb", "mongosh", "--quiet", "fixture", "--eval",
            'print(db.marker.findOne({_id:"persistencia"}).value)',
            workdir=Path(self.connect_yaml).parent,
        )
        if marker != "ok":
            raise RuntimeError("O marcador do MongoDB foi perdido.")
        current_backup = compose(
            self.connect_project, [self.connect_yaml], None,
            "exec", "-T", "mongodb", "sha256sum", "/backup/urbana-fixture.archive",
            workdir=Path(self.connect_yaml).parent,
        ).split()[0]
        if current_backup != backup_sha:
            raise RuntimeError("O backup no volume do Connect simulado foi alterado.")

    def wait_for_connect(self, workspace):
        deadline = monotonic() + 30
        while monotonic() < deadline:
            result = subprocess.run([
                "docker", "compose", "--project-name", self.connect_project,
                "--project-directory", str(workspace), "--file", str(self.connect_yaml),
                "exec", "-T", "api", "wget", "-q", "-O", "-", "http://127.0.0.1:8081/",
            ], capture_output=True, text=True)
            if result.returncode == 0 and "connect simulado" in result.stdout:
                return
            sleep(0.5)
        raise RuntimeError("A API simulada do Connect não voltou após a retomada.")

    def validate_isolation(self, site_cid, preview_network_name, mongo_container):
        mongo_cid = mongo_container["Id"]
        mongo_networks = mongo_container["NetworkSettings"]["Networks"]
        if len(mongo_networks) != 1:
            raise RuntimeError("O MongoDB simulado deveria ficar apenas na rede de dados.")
        mongo_network_name, mongo_network_info = next(iter(mongo_networks.items()))
        mongo_ip = mongo_network_info.get("IPAddress")
        if not mongo_ip or mongo_network_name == preview_network_name:
            raise RuntimeError("O site e o MongoDB simulado compartilham rede indevidamente.")
        site_info = inspect_container(site_cid)
        if set(site_info["NetworkSettings"]["Networks"]) != {preview_network_name}:
            raise RuntimeError("O site está conectado a mais de uma rede.")
        if project_networks(self.connect_project)[mongo_network_name]["internal"] is not True:
            raise RuntimeError("A rede de dados do Connect simulado não é interna.")
        assert_unpublished(mongo_cid, "mongodb simulado")
        api_cid = project_containers(self.connect_project)["api"]["Id"]
        assert_unpublished(api_cid, "API simulada do Connect")
        edge_info = inspect_container(self.edge_name)
        edge_networks = set(edge_info["NetworkSettings"]["Networks"])
        connect_networks = set(project_networks(self.connect_project))
        if edge_networks != {self.edge_front_name, preview_network_name} or edge_networks & connect_networks:
            raise RuntimeError("O proxy de prévia está conectado a uma rede inesperada.")
        dns_code = (
            "const dns=require('dns'); dns.lookup('mongodb', (err, addr) => {"
            " if (err) { console.log('BLOCKED ' + err.code); process.exit(0); }"
            " console.log('RESOLVED ' + addr); process.exit(1); });"
        )
        dns_result = docker("exec", site_cid, "node", "-e", dns_code)
        if not dns_result.startswith("BLOCKED"):
            raise RuntimeError("O site resolveu o nome do MongoDB simulado.")
        print("PASS Site não resolve o nome mongodb da rede do Connect", flush=True)
        tcp_code = (
            "const net=require('net'); const ip=process.argv[1];"
            "const s=net.connect({host:ip, port:27017}); let done=false;"
            "const finish=(msg,ok)=>{ if(done) return; done=true; s.destroy(); console.log(msg); process.exit(ok?0:1); };"
            "s.setTimeout(2000, () => finish('BLOCKED timeout', true));"
            "s.on('connect', () => finish('CONNECTED', false));"
            "s.on('error', (e) => finish('BLOCKED ' + (e.code || e.message), true));"
        )
        tcp_result = docker("exec", site_cid, "node", "-e", tcp_code, mongo_ip)
        if not tcp_result.startswith("BLOCKED"):
            raise RuntimeError(f"O site alcançou o MongoDB simulado em {mongo_ip}:27017.")
        print(f"PASS Site não alcança o MongoDB simulado ({tcp_result})", flush=True)

    def cleanup(self, workspace, preview_env_file):
        if not self.created:
            return
        try:
            docker("rm", "-f", "-v", self.edge_name, check=False)
        except Exception:
            pass
        try:
            docker("network", "rm", self.edge_front_name, check=False)
        except Exception:
            pass
        for project, files, env_file, workdir in (
            (self.preview_project, [COMPOSE], preview_env_file, ROOT),
            (self.connect_project, [self.connect_yaml], None, workspace),
        ):
            try:
                compose(project, files, env_file, "down", "-v", "--remove-orphans", workdir=workdir, check=False)
            except Exception:
                pass
        leftover_networks = []
        for project in (self.preview_project, self.connect_project):
            try:
                leftover_networks.extend(
                    docker("network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}").split()
                )
            except Exception:
                pass
        if leftover_networks:
            for network_id in leftover_networks:
                docker("network", "rm", network_id, check=False)
        print("PASS Recursos efêmeros do ensaio removidos", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-caddy-image", required=True,
                        help="Imagem oficial do Caddy já presente no cache local do Docker")
    parser.add_argument("--local-site-image", required=True,
                        help="Imagem candidata do site já presente no cache local do Docker")
    parser.add_argument("--local-mongo-image", default="mongo:8.0",
                        help="Imagem MongoDB já presente no cache local do Docker")
    options = parser.parse_args()
    Rehearsal(options).run()


if __name__ == "__main__":
    main()
