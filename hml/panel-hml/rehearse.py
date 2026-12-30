#!/usr/bin/env python3
"""Ensaia localmente o host do painel em homologação e seu gateway interno.

Usa somente Docker local por socket Unix, nomes .test, CA interna do Caddy e
upstreams simulados. Nao puxa imagens, nao altera DNS, /etc/hosts ou servicos
reais e nao imprime segredos temporarios.
"""

import argparse
import atexit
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
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic, sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
EDGE_CADDYFILE = ROOT / "Caddyfile.panel"
ENV_TEMPLATE = ROOT / "panel.env.example"
STACK_ENV_TEMPLATE = REPO / "hml" / "stack.env.example"
GATEWAY_CADDYFILE = REPO / "hml" / "asaas" / "Caddyfile.panel-gateway"
RECEIVER_CADDYFILE = REPO / "hml" / "asaas" / "Caddyfile.asaas"
HOSTINGER_CADDYFILE = REPO / "hml" / "hostinger" / "Caddyfile.asaas-hml"
CONNECT_COMPOSE = REPO / "hml" / "compose.yaml"
ASAAS_COMPOSE = REPO / "hml" / "asaas" / "compose.asaas.yaml"
DEFAULT_PANEL_HOST = "painel.urbanadobrasil.com"
PANEL_HOST_TEST = "painel.urbana.test"

HOST_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
DIGEST_PATTERN = re.compile(r"@sha256:[0-9a-f]{64}$")
FORBIDDEN_PANEL_HOSTS = {
    "www.urbanadobrasil.com",
    "urbanadobrasil.com",
    "app-hml.urbanadobrasil.com",
    "asaas-hml.urbanadobrasil.com",
}
EXPECTED_PANEL_ENV_KEYS = {"PANEL_HOST"}

API_LOGIN_BODY = (
    '{"email":"sintetica@urbana.test","password":"nao-e-segredo-real"}'
)


class LocalHTTPSConnection(http.client.HTTPSConnection):
    """Conecta em 127.0.0.1 preservando SNI e Host do endereco .test."""

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Checks:
    def __init__(self):
        self.count = 0

    def ok(self, message):
        self.count += 1
        print(f"PASS {message}", flush=True)


CHECKS = Checks()


_PROCESS_HOME = mkdtemp(prefix="urbana-panel-hml-process-")
atexit.register(shutil.rmtree, _PROCESS_HOME, ignore_errors=True)
PROCESS_ENV = {
    "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
    "HOME": _PROCESS_HOME,
    "DOCKER_CONFIG": _PROCESS_HOME,
    "DOCKER_CLI_HINTS": "false",
}


def run(command, *, check=True, input=None):
    result = subprocess.run(command, capture_output=True, text=True, input=input, env=PROCESS_ENV)
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"Falhou: {' '.join(command[:4])}...: {detail[:400]}")
    return result.stdout.strip()


def docker(*args, **kwargs):
    return run(["docker", *args], **kwargs)


def docker_capture(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, env=PROCESS_ENV)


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
            raise RuntimeError(f"Linha invalida no ambiente, linha {line_number}.")
        key, value = line.split("=", 1)
        if key in values:
            raise RuntimeError(f"Variavel repetida no ambiente: {key}.")
        values[key] = value
    return values


def write_env(path, values):
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    path.chmod(0o600)


def validate_panel_env(values):
    if set(values) != EXPECTED_PANEL_ENV_KEYS:
        raise RuntimeError(
            f"Ambiente do painel deve conter apenas {sorted(EXPECTED_PANEL_ENV_KEYS)}."
        )
    host = values["PANEL_HOST"]
    if not host:
        raise RuntimeError("PANEL_HOST precisa ser preenchido no arquivo privado.")
    validate_panel_host(host)


def validate_panel_host(host):
    if not HOST_PATTERN.fullmatch(host):
        raise RuntimeError(f"Host do painel invalido: {host!r}.")
    if host in FORBIDDEN_PANEL_HOSTS:
        raise RuntimeError(f"Host do painel nao pode reutilizar um endereco publico existente: {host}.")


def validate_templates():
    template_values = parse_env(ENV_TEMPLATE)
    if set(template_values) != EXPECTED_PANEL_ENV_KEYS:
        raise RuntimeError(f"Variaveis inesperadas em {ENV_TEMPLATE.name}.")
    if any(value for value in template_values.values()):
        raise RuntimeError(f"{ENV_TEMPLATE.name} nao pode conter valores preenchidos ou segredos.")
    stack_template = STACK_ENV_TEMPLATE.read_text(encoding="utf-8")
    if not re.search(r"(?m)^PANEL_HOST=" + re.escape(DEFAULT_PANEL_HOST) + r"$", stack_template):
        raise RuntimeError("stack.env.example deve documentar PANEL_HOST com o host reservado do painel.")
    for forbidden in ("BEGIN PRIVATE KEY", "ghp_", "sk-or-", "aact_hmlg"):
        if forbidden in stack_template or forbidden in ENV_TEMPLATE.read_text(encoding="utf-8"):
            raise RuntimeError("Arquivo de exemplo contem valor semelhante a segredo.")
    try:
        validate_panel_host("www.urbanadobrasil.com")
    except RuntimeError:
        pass
    else:
        raise RuntimeError("A validacao aceitou host publico existente como host do painel.")
    CHECKS.ok("arquivos de exemplo sem segredos e host publico rejeitado")


def local_image_reference(name):
    try:
        info = json.loads(docker("image", "inspect", name))[0]
    except RuntimeError:
        raise RuntimeError(
            f"Imagem local ausente: {name}. Carregue-a antes do ensaio; o ensaio nao puxa imagens."
        ) from None
    digests = [entry for entry in (info.get("RepoDigests") or []) if re.search(r"@sha256:[0-9a-f]{64}$", entry)]
    if not digests:
        raise RuntimeError(f"Imagem local sem referencia de repositorio por digest: {name}.")
    reference = sorted(digests)[0]
    resolved = json.loads(docker("image", "inspect", reference))[0]["Id"]
    if resolved != info["Id"]:
        raise RuntimeError(f"Digest divergente para a imagem local {name}.")
    return reference, info["Id"]


def synthetic_stack_env(panel_host=None):
    values = {
        "MONGO_IMAGE": "mongo@sha256:" + "1" * 64,
        "API_IMAGE": "urbana-connect@sha256:" + "2" * 64,
        "PAINEL_IMAGE": "urbana-connect-painel@sha256:" + "3" * 64,
        "HERMES_IMAGE": "hermes@sha256:" + "4" * 64,
        "PROXY_IMAGE": "squid@sha256:" + "5" * 64,
        "ASAAS_WEBHOOK_IMAGE": "caddy@sha256:" + "6" * 64,
        "OPERATOR_UI_IMAGE": "urbana-site@sha256:" + "7" * 64,
        "HML_API_PORT": "18081",
        "HML_ORIGIN": "https://app-hml.urbanadobrasil.com",
        "HERMES_API_SERVER_KEY": "fixture",
        "HERMES_INTERNAL_TOOL_TOKEN": "fixture",
        "HERMES_POC_API_TOKEN": "fixture",
        "HERMES_MODEL": "fixture",
        "PRIVATE_LINK_CODE_SECRET": "fixture",
        "OPENROUTER_API_KEY": "fixture",
        "BRIEFING_ARCHITECT_TOKEN": "c" * 64,
        "WHATSAPP_PHONE_NUMBER_ID": "0000000000",
        "HML_PANEL_GATEWAY_CONFIG_SHA256": "d" * 64,
    }
    if panel_host is not None:
        values["PANEL_HOST"] = panel_host
    return values


def validate_compose(workspace):
    base_env = workspace / "synthetic-base.env"
    write_env(base_env, synthetic_stack_env())
    base_rendered = json.loads(compose(
        "urbana-config-base", [CONNECT_COMPOSE], base_env, "config", "--format", "json",
        workdir=REPO / "hml",
    ))
    base_services = set(base_rendered["services"])
    if base_services != {"mongodb", "mongodb-init", "storage-init", "api", "hermes-profile", "hermes", "model-proxy"}:
        raise RuntimeError(f"Compose base inesperado: {sorted(base_services)}.")
    CHECKS.ok("Compose base de homologacao continua valido sem painel")

    for label, panel_host, expected_host in (
        ("padrao", None, DEFAULT_PANEL_HOST),
        ("sobrescrito", PANEL_HOST_TEST, PANEL_HOST_TEST),
    ):
        env_file = workspace / f"synthetic-asaas-{label}.env"
        write_env(env_file, synthetic_stack_env(panel_host))
        rendered = json.loads(compose(
            "urbana-config-asaas", [CONNECT_COMPOSE, ASAAS_COMPOSE], env_file,
            "config", "--format", "json", workdir=REPO / "hml",
        ))
        services = rendered["services"]
        for required in ("api", "mongodb", "panel", "panel-gateway", "asaas-webhook"):
            if required not in services:
                raise RuntimeError(f"Compose {label}: servico ausente {required}.")
        gateway = services["panel-gateway"]
        panel = services["panel"]
        api = services["api"]
        if not DIGEST_PATTERN.search(str(gateway.get("image", ""))):
            raise RuntimeError(f"Compose {label}: imagem do gateway sem digest.")
        if gateway.get("restart") != "unless-stopped":
            raise RuntimeError(f"Compose {label}: gateway sem reinicio controlado.")
        if float(gateway.get("cpus", 0)) <= 0 or int(gateway.get("mem_limit", 0)) <= 0:
            raise RuntimeError(f"Compose {label}: gateway sem limites de CPU/memoria.")
        if set((gateway.get("networks") or {}).keys()) != {"asaas_delivery", "asaas_webhook_edge"}:
            raise RuntimeError(f"Compose {label}: redes inesperadas no gateway.")
        if gateway.get("ports"):
            raise RuntimeError(f"Compose {label}: gateway publicou portas no host.")
        volumes = gateway.get("volumes") or []
        if len(volumes) != 1 or not str(volumes[0].get("source", "")).endswith("Caddyfile.panel-gateway") \
                or volumes[0].get("target") != "/etc/caddy/Caddyfile" or volumes[0].get("read_only") is not True:
            raise RuntimeError(f"Compose {label}: volume do gateway fora do esperado.")
        gateway_env = gateway.get("environment") or {}
        if gateway_env.get("PANEL_HOST") != expected_host:
            raise RuntimeError(f"Compose {label}: PANEL_HOST do gateway divergente.")
        labels = gateway.get("labels") or {}
        if labels.get("br.com.urbana.environment") != "homologation":
            raise RuntimeError(f"Compose {label}: gateway sem identificacao de ambiente homologation.")
        if not gateway.get("healthcheck"):
            raise RuntimeError(f"Compose {label}: gateway sem healthcheck.")
        if set((panel.get("networks") or {}).keys()) != {"asaas_delivery"}:
            raise RuntimeError(f"Compose {label}: painel deve ficar apenas na rede interna de entrega.")
        if panel.get("ports"):
            raise RuntimeError(f"Compose {label}: painel publicou portas no host.")
        if set((services["asaas-webhook"].get("networks") or {}).keys()) != {
            "asaas_delivery", "asaas_webhook_edge"
        }:
            raise RuntimeError(f"Compose {label}: receptor perdeu redes internas esperadas.")
        api_env = api.get("environment") or {}
        if str(api_env.get("OPERATOR_IDENTITY_ENABLED", "")).lower() != "true":
            raise RuntimeError(f"Compose {label}: identidade do operador deve estar ligada no painel de homologacao.")
        if api_env.get("OPERATOR_IDENTITY_ORIGIN") != f"https://{expected_host}":
            raise RuntimeError(f"Compose {label}: origem da identidade do operador divergente.")
        if api_env.get("OPERATOR_PANEL_BASE_URL") != f"https://{expected_host}":
            raise RuntimeError(f"Compose {label}: base do painel do operador divergente.")
        if str(api_env.get("OPERATOR_PANEL_ENABLED", "")).lower() != "false":
            raise RuntimeError(f"Compose {label}: painel legado deve ficar desligado.")
        if str(api_env.get("HERMES_POC_ENABLED", "")).lower() != "false":
            raise RuntimeError(f"Compose {label}: simulacao Hermes deve ficar desligada.")
        if str(api_env.get("HERMES_CHANNEL_ENABLED", "")).lower() != "true":
            raise RuntimeError(f"Compose {label}: canal oficial Hermes deve ficar ligado por padrao.")
        if str(api_env.get("PAYMENTS_POC_API_ENABLED", "")).lower() != "false":
            raise RuntimeError(f"Compose {label}: API POC de pagamentos deve ficar desligada.")
        if str(api_env.get("OPERATOR_PANEL_API_TOKEN", "")) != "":
            raise RuntimeError(f"Compose {label}: token comum do painel deve estar ausente/vazio.")
        if str(api_env.get("OPERATOR_LEGACY_RECONCILIATION_ENABLED", "")).lower() != "false":
            raise RuntimeError(f"Compose {label}: conciliacao legada deve ficar default-off.")
        if (services["asaas-webhook"].get("environment") or {}).get("PANEL_HOST") != expected_host:
            raise RuntimeError(f"Compose {label}: receptor sem PANEL_HOST para o redirecionamento.")
        published = []
        for name, service in services.items():
            for port in service.get("ports") or []:
                published.append((name, port))
        if len(published) != 1:
            raise RuntimeError(f"Compose {label}: apenas a API deve publicar porta no loopback: {published}")
        name, port = published[0]
        if name != "api" or port.get("host_ip") != "127.0.0.1" or port.get("target") != 8081 \
                or str(port.get("published")) != "18081":
            raise RuntimeError(f"Compose {label}: publicacao inesperada de porta: {name} {port}.")
        for network_name in ("data_isolated", "asaas_delivery", "asaas_webhook_edge"):
            if rendered["networks"][network_name].get("internal") is not True:
                raise RuntimeError(f"Compose {label}: rede {network_name} deveria ser interna.")
        CHECKS.ok(f"Compose homologacao {label}: gateway isolado, painel sem borda e API so no loopback")


def validate_caddy(workspace, caddy_ref):
    gateway_copy = workspace / "Caddyfile.panel-gateway"
    receiver_copy = workspace / "Caddyfile.asaas"
    hostinger_copy = workspace / "Caddyfile.asaas-hml"
    shutil.copy2(GATEWAY_CADDYFILE, gateway_copy)
    shutil.copy2(RECEIVER_CADDYFILE, receiver_copy)
    shutil.copy2(HOSTINGER_CADDYFILE, hostinger_copy)
    edge_wrapper = workspace / "edge.Caddyfile"
    edge_wrapper.write_text(
        "{\n\tadmin off\n\tlocal_certs\n\tauto_https disable_redirects\n}\n"
        "import /etc/caddy/Caddyfile.panel\n",
        encoding="utf-8",
    )
    env_file = workspace / "caddy-panel.env"
    write_env(env_file, {"PANEL_HOST": PANEL_HOST_TEST})
    version = run([
        "docker", "run", "--rm", "--pull", "never", "--network", "none",
        "--entrypoint", "caddy", caddy_ref, "version",
    ]).splitlines()[0]
    for label, config in (
        ("gateway interno", "Caddyfile.panel-gateway"),
        ("receptor existente", "Caddyfile.asaas"),
        ("hosts existentes do hostinger", "Caddyfile.asaas-hml"),
    ):
        docker(
            "run", "--rm", "--pull", "never", "--network", "none",
            "-v", f"{workspace}:/etc/caddy:ro", "--env-file", str(env_file),
            "--entrypoint", "caddy", caddy_ref,
            "validate", "--config", f"/etc/caddy/{config}", "--adapter", "caddyfile",
        )
        CHECKS.ok(f"Caddy {label} validado ({version})")
    edge_copy = workspace / "Caddyfile.panel"
    shutil.copy2(EDGE_CADDYFILE, edge_copy)
    docker(
        "run", "--rm", "--pull", "never", "--network", "none",
        "-v", f"{workspace}:/etc/caddy:ro", "--env-file", str(env_file),
        "--entrypoint", "caddy", caddy_ref,
        "validate", "--config", "/etc/caddy/edge.Caddyfile", "--adapter", "caddyfile",
    )
    CHECKS.ok(f"Caddy borda do painel validado ({version})")
    if not os.access(GATEWAY_CADDYFILE, os.R_OK):
        raise RuntimeError("Caddyfile do gateway precisa ser legivel.")


def write_fixtures(workspace, session_token, architect_token):
    api_config = f"""\
{{
	admin off
	auto_https off
}}

(api_echo) {{
	header Content-Type "text/plain; charset=utf-8"
	header Cache-Control "no-store"
	respond "reached=api method={{http.request.method}} uri={{http.request.uri}} origin={{http.request.header.Origin}} idempotency={{http.request.header.Idempotency-Key}} proto={{http.request.header.X-Forwarded-Proto}} host={{http.request.host}} authorization={{http.request.header.Authorization}}" 200
}}

:8081 {{
	header X-Fixture-Hit "api"
	header -Server

	@health {{
		method GET
		path /__health
	}}
	@api_login_ok {{
		method POST
		path /api/operator/session
		header Origin "https://{PANEL_HOST_TEST}"
	}}
	@api_login_bad {{
		method POST
		path /api/operator/session
		not header Origin "https://{PANEL_HOST_TEST}"
	}}
	@api_logout_ok {{
		method DELETE
		path /api/operator/session
		header Origin "https://{PANEL_HOST_TEST}"
		header Cookie "__Host-urbana-operator={session_token}"
	}}
	@api_logout_bad_origin {{
		method DELETE
		path /api/operator/session
		not header Origin "https://{PANEL_HOST_TEST}"
	}}
	@api_logout_no_session {{
		method DELETE
		path /api/operator/session
		header Origin "https://{PANEL_HOST_TEST}"
		not header Cookie "__Host-urbana-operator={session_token}"
	}}
	@api_session_ok {{
		method GET
		path /api/operator/session
		header Cookie "__Host-urbana-operator={session_token}"
	}}
	@api_session_unauthorized {{
		method GET
		path /api/operator/session
		not header Cookie "__Host-urbana-operator={session_token}"
	}}
	@api_operator_get {{
		method GET
		path_regexp ^/api/operator/(accounts|accounts/[A-Za-z0-9._:-]{{1,160}}|conversations|conversations/[A-Za-z0-9._:-]{{1,160}})$
		header Cookie "__Host-urbana-operator={session_token}"
	}}
	@api_operator_post {{
		method POST
		path_regexp ^/api/operator/(session/activity|session/password|accounts|accounts/[A-Za-z0-9._:-]{{1,160}}/(access-reset|deactivate|reactivate)|conversations/[A-Za-z0-9._:-]{{1,160}}/(assume|messages|messages/reconcile|ownership/urba|release))$
		header Origin "https://{PANEL_HOST_TEST}"
		header Cookie "__Host-urbana-operator={session_token}"
	}}
	@api_first_access {{
		method POST
		path /api/operator/session/first-access
		header Origin "https://{PANEL_HOST_TEST}"
	}}
	@api_health {{
		method GET
		path /api/v1/health
	}}
	@api_meta_verify {{
		method GET POST
		path /api/webhook
	}}
	@api_asaas_webhook {{
		method POST
		path /api/payments/asaas/webhook
	}}
	@api_client_pages {{
		method GET POST
		path /pagamento/dados-fiscais/* /briefing/* /briefing-assets/* /termos/* /consentimento-menores/*
	}}

	handle @health {{
		respond "ok" 200
	}}
	handle @api_login_ok {{
		header Content-Type "application/json; charset=utf-8"
		header Set-Cookie "__Host-urbana-operator={session_token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=3600"
		respond "{{\\"id\\":\\"conta-sintetica\\",\\"name\\":\\"Pessoa Sintetica\\",\\"email\\":\\"sintetica@urbana.test\\",\\"role\\":\\"CEO\\"}}" 200
	}}
	handle @api_login_bad {{
		header Content-Type "application/json; charset=utf-8"
		respond "{{\\"error\\":\\"origin_not_allowed\\"}}" 403
	}}
	handle @api_logout_ok {{
		header Set-Cookie "__Host-urbana-operator=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict"
		respond "" 204
	}}
	handle @api_logout_bad_origin {{
		header Content-Type "application/json; charset=utf-8"
		respond "{{\\"error\\":\\"origin_not_allowed\\"}}" 403
	}}
	handle @api_logout_no_session {{
		header Content-Type "application/json; charset=utf-8"
		respond "{{\\"error\\":\\"session_required\\"}}" 401
	}}
	handle @api_session_ok {{
		header Content-Type "application/json; charset=utf-8"
		respond "{{\\"id\\":\\"conta-sintetica\\",\\"name\\":\\"Pessoa Sintetica\\",\\"email\\":\\"sintetica@urbana.test\\",\\"role\\":\\"CEO\\"}}" 200
	}}
	handle @api_session_unauthorized {{
		header Content-Type "application/json; charset=utf-8"
		respond "{{\\"error\\":\\"session_required\\"}}" 401
	}}
	handle @api_operator_get {{
		import api_echo
	}}
	handle @api_operator_post {{
		import api_echo
	}}
	handle @api_first_access {{
		import api_echo
	}}
	handle @api_health {{
		respond "OK" 200
	}}
	handle @api_meta_verify {{
		respond "webhook-meta" 200
	}}
	handle @api_asaas_webhook {{
		respond "webhook-asaas" 200
	}}
	handle @api_client_pages {{
		respond "client-page" 200
	}}
	handle {{
		respond "api-unexpected" 418
	}}
}}
"""
    panel_config = f"""\
{{
	admin off
	auto_https off
}}

:8080 {{
	header X-Fixture-Hit "panel"
	header -Server
	route {{
		@health {{
			method GET
			path /health
		}}
		respond @health "ok" 200
		@panel_cookie_leak {{
			method GET HEAD
			path /painel/revisao /painel/revisao/* /assets/*
			header Cookie "*"
		}}
		respond @panel_cookie_leak "cookie_leak" 418
		@panel_auth_leak {{
			method GET HEAD
			path /painel/revisao /painel/revisao/* /assets/*
			header Authorization "*"
		}}
		respond @panel_auth_leak "auth_leak" 418
		@panel_ok {{
			method GET HEAD
			path /painel/revisao /painel/revisao/* /assets/*
		}}
		header @panel_ok Cache-Control "no-store"
		respond @panel_ok "panel_reached uri={{http.request.uri}}" 200
		@architect_cookie_leak {{
			method GET POST
			path /api/briefing/architect/*
			header Cookie "*"
		}}
		respond @architect_cookie_leak "cookie_leak" 418
		@architect_origin_leak {{
			method GET POST
			path /api/briefing/architect/*
			header Origin "*"
		}}
		respond @architect_origin_leak "origin_leak" 418
		@architect_ok {{
			method GET POST
			path /api/briefing/architect/*
			header Authorization "Bearer {architect_token}"
		}}
		header @architect_ok Cache-Control "no-store"
		respond @architect_ok "architect_reached uri={{http.request.uri}}" 200
		@architect_unauthorized {{
			method GET POST
			path /api/briefing/architect/*
		}}
		header @architect_unauthorized Cache-Control "no-store"
		respond @architect_unauthorized "{{\\"error\\":\\"architect_unauthorized\\"}}" 401
		@panel_unknown {{
			path /painel/*
		}}
		respond @panel_unknown "panel_unknown" 404
		respond "panel-unexpected" 418
	}}
}}
"""
    operator_ui_config = """\
{
	admin off
	auto_https off
}

(to_connect) {
	rewrite * /api/operator{uri}
	reverse_proxy api:8081 {
		header_up Host urbana-connect
		header_up X-Forwarded-Proto https
		header_up -Authorization
		header_up -Proxy-Authorization
		header_down -Server
	}
}

:3000 {
	header X-Operator-UI-Hit "operator-ui"
	header -Server
	@pages {
		method GET HEAD
		path / /login /primeiro-acesso /atendimento /equipe /senha /painel/decors /_next/static/* /urbana/* /favicon.ico /icon.png /apple-icon.png
	}
	handle @pages {
		header Cache-Control "private, no-store"
		respond "operator_ui_page uri={http.request.uri}" 200
	}
	handle_path /api/panel/* {
		@api_session {
			method GET HEAD POST DELETE
			path /session
		}
		handle @api_session {
			import to_connect
		}
		@api_read {
			method GET HEAD
			path_regexp ^/(accounts|accounts/[A-Za-z0-9._:-]{1,160}|conversations|conversations/[A-Za-z0-9._:-]{1,160})$
		}
		handle @api_read {
			import to_connect
		}
		@api_write {
			method POST
			path_regexp ^/(session/activity|session/password|session/first-access|accounts|accounts/[A-Za-z0-9._:-]{1,160}/(access-reset|deactivate|reactivate)|conversations/[A-Za-z0-9._:-]{1,160}/(assume|messages|messages/reconcile|ownership/urba|release))$
		}
		handle @api_write {
			import to_connect
		}
		respond `{"error":"not_found"}` 404
	}
	handle_errors {
		@unavailable expression {http.error.status_code} >= 500
		handle @unavailable {
			header Content-Type "application/json; charset=utf-8"
			header Cache-Control "private, no-store"
			respond `{"error":"operator_unavailable"}` 503
		}
		handle {
			header Content-Type "application/json; charset=utf-8"
			header Cache-Control "private, no-store"
			respond `{"error":"operator_unavailable"}` 503
		}
	}
	respond `{"error":"not_found"}` 404
}
"""
    site_config = """\
{
	admin off
	auto_https off
}

:8080 {
	header X-Fixture-Hit "site"
	header -Server
	route {
		@root {
			method GET
			path /
		}
		respond @root "site_institucional_sintetico" 200
		@blocked {
			path /api/* /painel*
		}
		respond @blocked "site_sem_api" 404
		respond "site_not_found" 404
	}
}
"""
    edge_wrapper = f"""\
{{
	admin off
	local_certs
	auto_https disable_redirects
}}
import /etc/caddy/Caddyfile.panel

app-hml.urbana.test {{
	reverse_proxy asaas-webhook:8080
}}

publico.urbana.test {{
	reverse_proxy site-public:8080
}}

invasor.urbana.test {{
	reverse_proxy panel-gateway:8080
}}
"""
    files = {
        "api.Caddyfile": api_config,
        "panel.Caddyfile": panel_config,
        "operator-ui.Caddyfile": operator_ui_config,
        "site.Caddyfile": site_config,
        "edge.Caddyfile": edge_wrapper,
    }
    for name, content in files.items():
        path = workspace / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o644)
    shutil.copy2(GATEWAY_CADDYFILE, workspace / "Caddyfile.panel-gateway")
    shutil.copy2(RECEIVER_CADDYFILE, workspace / "Caddyfile.asaas")
    shutil.copy2(EDGE_CADDYFILE, workspace / "Caddyfile.panel")
    for name in ("Caddyfile.panel-gateway", "Caddyfile.asaas", "Caddyfile.panel"):
        (workspace / name).chmod(0o644)


def https_request(port, host, method, path, ca_file, *, headers=None, body=None):
    context = ssl.create_default_context(cafile=str(ca_file))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = LocalHTTPSConnection(host, port, context=context, timeout=8)
    request_headers = {"Host": host, "Accept": "*/*", "Connection": "close"}
    request_headers.update(headers or {})
    if body is not None and "Content-Length" not in request_headers:
        request_headers["Content-Length"] = str(len(body))
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        payload = response.read()
        header_values = {}
        set_cookies = []
        for key, value in response.getheaders():
            lowered = key.lower()
            if lowered == "set-cookie":
                set_cookies.append(value)
            elif lowered in header_values:
                header_values[lowered] = f"{header_values[lowered]}, {value}"
            else:
                header_values[lowered] = value
        return response.status, header_values, set_cookies, payload
    finally:
        connection.close()


def expect_https(port, host, method, path, expected_status, ca_file, *, headers=None, body=None,
                 required_headers=None, forbidden_headers=None, body_contains=None, body_absent=None,
                 forbid_set_cookie=False, forbid_fixture_hits=None, location=None, label=None):
    status, response_headers, set_cookies, payload = https_request(
        port, host, method, path, ca_file, headers=headers, body=body
    )
    label = label or f"{method} https://{host}{path}"
    if status != expected_status:
        raise RuntimeError(f"{label}: HTTP {status}, esperado {expected_status}.")
    for key, expected_value in (required_headers or {}).items():
        actual = response_headers.get(key.lower(), "")
        if expected_value not in actual:
            raise RuntimeError(f"{label}: cabecalho {key} ausente ou divergente.")
    for key in forbidden_headers or []:
        if key.lower() in response_headers:
            raise RuntimeError(f"{label}: cabecalho proibido presente: {key}.")
    if location is not None and response_headers.get("location") != location:
        raise RuntimeError(f"{label}: Location divergente.")
    for snippet in body_contains or []:
        if snippet not in payload.decode("utf-8", errors="replace"):
            raise RuntimeError(f"{label}: corpo sem o trecho esperado.")
    for snippet in body_absent or []:
        if snippet in payload.decode("utf-8", errors="replace"):
            raise RuntimeError(f"{label}: corpo contem trecho proibido.")
    if forbid_set_cookie and set_cookies:
        raise RuntimeError(f"{label}: resposta inesperada com Set-Cookie.")
    if forbid_fixture_hits is not None:
        for header_name in ("x-fixture-hit", "x-operator-ui-hit"):
            hit = response_headers.get(header_name)
            if hit is not None and hit in forbid_fixture_hits:
                raise RuntimeError(f"{label}: requisicao bloqueada alcancou upstream simulado.")
    CHECKS.ok(label)
    return status, response_headers, set_cookies, payload


class Rehearsal:
    def __init__(self, options):
        self.options = options
        self.caddy_ref = None
        self.caddy_id = None
        self.prefix = f"urbana-panel-hml-{uuid4().hex[:8]}"
        self.front_network = f"{self.prefix}-front"
        self.edge_network = f"{self.prefix}-edge"
        self.delivery_network = f"{self.prefix}-delivery"
        self.container_names = {}
        self.networks = []
        self.created = False

    def container(self, service):
        return f"{self.prefix}-{service}"

    def check_local_docker(self):
        context = docker("context", "show")
        endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith("unix://") or os.environ.get("DOCKER_HOST"):
            raise SystemExit("Use um contexto Docker local por socket Unix com DOCKER_HOST unset.")
        self.caddy_ref, self.caddy_id = local_image_reference(self.options.local_caddy_image)
        print(f"Caddy local: {self.caddy_ref}", flush=True)

    def validate_configuration(self, workspace):
        validate_templates()
        validate_compose(workspace)
        validate_caddy(workspace, self.caddy_ref)

    def create_networks(self):
        docker("network", "create", self.front_network)
        self.networks.append(self.front_network)
        docker("network", "create", "--internal", self.edge_network)
        self.networks.append(self.edge_network)
        docker("network", "create", "--internal", self.delivery_network)
        self.networks.append(self.delivery_network)

    def create_container(self, service, name, first_network, aliases, config_path, env_file=None,
                         publish=None, extra_mounts=None):
        container_name = self.container(service)
        args = [
            "create", "--pull", "never", "--name", container_name,
            "--network", first_network,
        ]
        for alias in aliases:
            args.extend(["--network-alias", alias])
        if publish:
            args.extend(["--publish", publish])
        args.extend([
            "--mount", f"type=bind,src={config_path},dst=/etc/caddy/Caddyfile,readonly",
        ])
        for source, target in extra_mounts or []:
            args.extend(["--mount", f"type=bind,src={source},dst={target},readonly"])
        if env_file is not None:
            args.extend(["--env-file", str(env_file)])
        args.append(self.caddy_ref)
        docker(*args)
        self.container_names[service] = container_name

    def connect_network(self, service, network, alias=None):
        container_name = self.container_names[service]
        command = ["network", "connect"]
        if alias:
            command.extend(["--alias", alias])
        command.extend([network, container_name])
        docker(*command)

    def start_containers(self, workspace):
        self.created = True
        panel_env = workspace / "panel.env"
        write_env(panel_env, {"PANEL_HOST": PANEL_HOST_TEST})
        if (panel_env.stat().st_mode & 0o777) != 0o600:
            raise RuntimeError("Arquivo de ambiente do ensaio deveria ser privado.")
        self.create_networks()
        self.create_container("api", "api", self.delivery_network, ["api", "urbana-connect"],
                              workspace / "api.Caddyfile")
        self.create_container("panel", "panel", self.delivery_network, ["panel"],
                              workspace / "panel.Caddyfile")
        self.create_container("operator-ui", "operator-ui", self.delivery_network, ["operator-ui"],
                              workspace / "operator-ui.Caddyfile")
        self.create_container("site", "site", self.front_network, ["site-public"],
                              workspace / "site.Caddyfile")
        self.create_container("receiver", "asaas-webhook", self.edge_network, ["asaas-webhook"],
                              workspace / "Caddyfile.asaas", env_file=panel_env)
        self.connect_network("receiver", self.delivery_network)
        self.create_container("gateway", "panel-gateway", self.edge_network, ["panel-gateway"],
                              workspace / "Caddyfile.panel-gateway", env_file=panel_env)
        self.connect_network("gateway", self.delivery_network)
        self.create_container("edge", "edge", self.front_network, [], workspace / "edge.Caddyfile",
                              env_file=panel_env, publish="127.0.0.1::443",
                              extra_mounts=[(workspace / "Caddyfile.panel", "/etc/caddy/Caddyfile.panel")])
        self.connect_network("edge", self.edge_network)
        for service in ("api", "panel", "operator-ui", "site", "receiver", "gateway", "edge"):
            docker("start", self.container_names[service])

    def edge_port(self):
        deadline = monotonic() + 10
        bindings = []
        while monotonic() < deadline:
            info = json.loads(docker("inspect", self.container_names["edge"]))[0]
            bindings = (info.get("NetworkSettings", {}).get("Ports") or {}).get("443/tcp") or []
            if info["State"]["Status"] == "running" and bindings:
                break
            if info["State"]["Status"] == "exited":
                logs = docker_capture("logs", self.container_names["edge"])
                raise RuntimeError(f"O proxy local encerrou ao iniciar: {(logs.stderr or logs.stdout)[-500:]}")
            sleep(0.2)
        if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
            raise RuntimeError(f"O proxy local do ensaio precisa escutar somente no loopback: {bindings}.")
        return int(docker("port", self.container_names["edge"], "443/tcp").rsplit(":", 1)[1])

    def wait_root_certificate(self, workspace):
        certificate = workspace / "caddy-root.crt"
        deadline = monotonic() + 20
        while monotonic() < deadline:
            result = subprocess.run(
                ["docker", "exec", self.container_names["edge"], "cat",
                 "/data/caddy/pki/authorities/local/root.crt"],
                capture_output=True, env=PROCESS_ENV,
            )
            if result.returncode == 0 and result.stdout:
                certificate.write_bytes(result.stdout)
                return certificate
            sleep(0.2)
        raise RuntimeError("Nao foi possivel obter o certificado local do Caddy do ensaio.")

    def wait_https_ready(self, port, ca_file):
        deadline = monotonic() + 20
        last_error = None
        while monotonic() < deadline:
            try:
                status, _, _, _ = https_request(port, "publico.urbana.test", "GET", "/", ca_file)
                status_login, _, _, _ = https_request(
                    port, PANEL_HOST_TEST, "GET", "/login", ca_file
                )
                status_review, _, _, _ = https_request(
                    port, "app-hml.urbana.test", "GET", "/painel/revisao", ca_file
                )
                if status == 200 and status_login == 200 and status_review == 200:
                    return
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                last_error = error
            sleep(0.25)
        raise RuntimeError(f"A borda HTTPS do ensaio nao ficou pronta: {last_error}")

    def panel_headers(self):
        return {
            "cache-control": "private, no-store",
            "x-urbana-environment": "homologation",
            "x-robots-tag": "noindex",
            "referrer-policy": "no-referrer",
            "x-content-type-options": "nosniff",
            "x-frame-options": "DENY",
        }

    def assert_panel_cache_headers(self, port, host, method, path, expected_status, ca_file, *,
                                   headers=None, body=None, extra=None, body_contains=None,
                                   body_absent=None, forbid_set_cookie=False, forbidden_headers=None,
                                   forbid_fixture_hits=None, label=None):
        return expect_https(
            port, host, method, path, expected_status, ca_file,
            headers=headers, body=body,
            required_headers={**self.panel_headers(), **(extra or {})},
            forbidden_headers=forbidden_headers,
            body_contains=body_contains, body_absent=body_absent,
            forbid_set_cookie=forbid_set_cookie,
            forbid_fixture_hits=forbid_fixture_hits, label=label,
        )

    def run(self):
        self.check_local_docker()
        with TemporaryDirectory(prefix="urbana-panel-hml-") as temporary:
            workspace = Path(temporary)
            workspace.chmod(0o755)
            session_token = secrets.token_hex(32)
            architect_token = secrets.token_hex(32)
            self.validate_configuration(workspace)
            write_fixtures(workspace, session_token, architect_token)
            try:
                self.run_with_docker(workspace, session_token, architect_token)
            finally:
                self.cleanup()
        print(f"PASS {CHECKS.count} verificacoes concluidas", flush=True)

    def run_with_docker(self, workspace, session_token, architect_token):
        self.start_containers(workspace)
        port = self.edge_port()
        certificate = self.wait_root_certificate(workspace)
        self.wait_https_ready(port, certificate)
        panel_host = PANEL_HOST_TEST
        panel_origin = f"https://{panel_host}"
        cookie_header = f"__Host-urbana-operator={session_token}"
        architect_auth = f"Bearer {architect_token}"
        base_headers = {"cache-control": "private, no-store"}

        # HOST PUBLICO DO SITE E ACESSO A API
        expect_https(
            port, "publico.urbana.test", "GET", "/", 200, certificate,
            body_contains=["site_institucional_sintetico"],
            label="GET publico/ -> site publico preservado",
        )
        for method, path in (
            ("GET", "/api/operator/session"),
            ("POST", "/api/operator/session"),
            ("GET", "/api/panel/session"),
            ("GET", "/api/panel/conversations"),
            ("GET", "/api/v1/health"),
            ("GET", "/painel"),
            ("POST", "/api/webhook"),
        ):
            expect_https(
                port, "publico.urbana.test", method, path, 404, certificate,
                body_contains=["site_sem_api"],
                forbid_fixture_hits={"api", "panel", "operator-ui"},
                label=f"{method} publico{path} -> 404 sem API",
            )
        expect_https(
            port, "publico.urbana.test", "GET", "/login", 404, certificate,
            body_contains=["site_not_found"],
            forbid_fixture_hits={"api", "panel", "operator-ui"},
            label="GET publico/login -> 404 login nao vaza no site publico",
        )

        # RECEPTOR EXISTENTE (APP-HML): REVISAO/ARQUIVOS/RECEPTOR PRESERVADOS, OPERADOR FECHADO
        expect_https(
            port, "app-hml.urbana.test", "GET", "/painel/revisao?briefingId=sintetico", 200, certificate,
            body_contains=["panel_reached"],
            required_headers=base_headers,
            label="GET app-hml/painel/revisao -> revisao preservada",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET", "/painel/revisao/", 200, certificate,
            body_contains=["panel_reached"],
            label="GET app-hml/painel/revisao/ -> link preservado",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET", "/assets/app.js", 200, certificate,
            body_contains=["panel_reached"],
            label="GET app-hml/assets/app.js -> recurso estatico preservado",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET", "/api/briefing/architect/queue", 200, certificate,
            headers={"Authorization": architect_auth},
            body_contains=["architect_reached"],
            label="GET app-hml/api/briefing/architect/queue -> credencial da arquiteta preservada",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET",
            "/api/briefing/architect/queue", 401, certificate,
            headers={"Authorization": "Bearer credencial-sintetica-invalida"},
            body_contains=["architect_unauthorized"],
            label="GET app-hml/api/briefing/architect/queue com credencial invalida -> 401",
        )
        expect_https(
            port, "app-hml.urbana.test", "POST", "/api/briefing/architect/briefing-1/delivery", 200,
            certificate, headers={"Authorization": architect_auth},
            body_contains=["architect_reached"],
            label="POST app-hml/api/briefing/architect/.../delivery -> entrega preservada",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET", "/api/webhook", 200, certificate,
            body_contains=["webhook-meta"],
            label="GET app-hml/api/webhook -> receptor preservado",
        )
        expect_https(
            port, "app-hml.urbana.test", "POST", "/api/payments/asaas/webhook", 200, certificate,
            body_contains=["webhook-asaas"],
            label="POST app-hml/api/payments/asaas/webhook -> receptor preservado",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET", "/pagamento/dados-fiscais/sintetico", 200, certificate,
            body_contains=["client-page"],
            label="GET app-hml/pagamento/dados-fiscais -> pagina da cliente preservada",
        )
        for method, path in (
            ("GET", "/painel/outro"),
            ("POST", "/painel"),
            ("GET", "/login"),
            ("GET", "/api/operator/session"),
            ("POST", "/api/operator/session"),
            ("GET", "/api/operator/accounts"),
            ("GET", "/api/operator/conversations"),
            ("POST", "/api/operator/conversations/poc:ana/release"),
            ("POST", "/api/operator/conversations/poc:ana/messages/reconcile"),
            ("GET", "/api/panel/session"),
            ("POST", "/api/panel/conversations/poc:ana/assume"),
            ("GET", "/api/v1/health"),
            ("GET", "/fora-da-lista"),
        ):
            expect_https(
                port, "app-hml.urbana.test", method, path, 404, certificate,
                body_absent=["panel_reached", "operator_ui_page", "reached=api", "client-page"],
                forbid_fixture_hits={"api", "panel", "operator-ui"},
                label=f"{method} app-hml{path} -> 404 sem operador/API",
            )

        expect_https(
            port, "app-hml.urbana.test", "GET", "/painel", 302, certificate,
            required_headers=base_headers,
            location=f"https://{PANEL_HOST_TEST}/painel",
            forbid_fixture_hits={"api", "panel", "site"},
            label="GET app-hml/painel -> redirecionamento temporario ao novo host",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET", "/painel/", 302, certificate,
            location=f"https://{PANEL_HOST_TEST}/painel/",
            label="GET app-hml/painel/ -> redirecionamento temporario ao novo host",
        )
        expect_https(
            port, "app-hml.urbana.test", "GET", "/painel?origem=legado", 302, certificate,
            location=f"https://{PANEL_HOST_TEST}/painel?origem=legado",
            label="GET app-hml/painel com consulta -> consulta preservada no redirecionamento",
        )

        # ENTRADA ANTIGA NO NOVO HOST -> REDIRECIONAMENTO PARA LOGIN DO OPERATOR-UI
        for method, path, expected_location in (
            ("GET", "/painel", f"https://{panel_host}/login?"),
            ("HEAD", "/painel", f"https://{panel_host}/login?"),
            ("GET", "/painel/", f"https://{panel_host}/login?"),
            ("GET", "/painel?origem=legado", f"https://{panel_host}/login?origem=legado"),
            ("GET", "/painel/?x=1", f"https://{panel_host}/login?x=1"),
        ):
            status, headers, set_cookies, body = expect_https(
                port, panel_host, method, path, 302, certificate,
                headers={"Cookie": "sintetico=1", "Authorization": "Bearer sintetico"},
                required_headers={**self.panel_headers(),
                                  "strict-transport-security": "max-age="},
                location=expected_location, forbid_set_cookie=True,
                forbid_fixture_hits={"api", "panel", "site", "operator-ui"},
                label=f"{method} painel{path} -> 302 Location {expected_location}",
            )
            if set_cookies:
                raise RuntimeError("Redirecionamento de /painel nao pode emitir cookie.")

        status, headers, set_cookies, body = self.assert_panel_cache_headers(
            port, panel_host, "GET", "/login", 200, certificate,
            body_contains=["operator_ui_page uri=/login"],
            extra={"x-operator-ui-hit": "operator-ui",
                   "strict-transport-security": "max-age="},
            label="GET painel/login -> 200 servido pelo operator-ui separado",
        )
        for path in (
            "/",
            "/primeiro-acesso",
            "/atendimento",
            "/equipe",
            "/senha",
            "/painel/decors",
            "/_next/static/app.js",
            "/urbana/logo.svg",
            "/favicon.ico",
            "/icon.png",
            "/apple-icon.png",
        ):
            self.assert_panel_cache_headers(
                port, panel_host, "GET", path, 200, certificate,
                body_contains=["operator_ui_page", f"uri={path}"],
                extra={"x-operator-ui-hit": "operator-ui",
                       "strict-transport-security": "max-age="},
                label=f"GET painel{path} -> pagina servida pelo operator-ui",
            )
        self.assert_panel_cache_headers(
            port, panel_host, "POST", "/login", 404, certificate,
            body_contains=['"error":"not_found"'],
            forbid_fixture_hits={"api", "panel", "operator-ui", "site"},
            label="POST painel/login -> 404 no gateway sem alcancar operator-ui",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/painel/desconhecido", 404, certificate,
            body_contains=['"error":"not_found"'],
            forbid_fixture_hits={"api", "panel", "operator-ui", "site"},
            label="GET painel/painel/desconhecido -> 404 no gateway sem alcancar o painel",
        )

        # REVISAO NO PAINEL LEGADO: COOKIE E CREDENCIAL NAO VAZAM
        status, headers, set_cookies, body = self.assert_panel_cache_headers(
            port, panel_host, "GET", "/painel/revisao?briefingId=sintetico", 200, certificate,
            headers={"Cookie": "sintetico=1", "Authorization": "Bearer sintetico",
                     "Origin": "https://origem-estrangeira.urbana.test"},
            body_contains=["panel_reached", "?briefingId=sintetico"],
            extra={"strict-transport-security": "max-age="},
            label="GET painel/painel/revisao -> SPA legada preservada sem cache",
        )
        if b"cookie_leak" in body or b"auth_leak" in body:
            raise RuntimeError("O painel legado recebeu cookie ou credencial do navegador.")
        CHECKS.ok("Cookie e Authorization nao chegam ao container do painel legado")
        for path, marker in (
            ("/painel/revisao/", "panel_reached"),
            ("/painel/revisao/abc/deep-link", "panel_reached"),
            ("/assets/app.js", "panel_reached"),
        ):
            self.assert_panel_cache_headers(
                port, panel_host, "GET", path, 200, certificate,
                headers={"Cookie": cookie_header},
                body_contains=[marker],
                label=f"GET painel{path} -> preservado",
            )

        # ARQUITETA PELO HOST DO PAINEL
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/api/briefing/architect/queue", 200, certificate,
            headers={"Authorization": architect_auth, "Cookie": cookie_header,
                     "Origin": "https://origem-estrangeira.urbana.test"},
            body_contains=["architect_reached"],
            label="GET painel/api/briefing/architect/queue -> credencial preservada sem cookie/origem",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/briefing/architect/briefing-1/delivery", 200, certificate,
            headers={"Authorization": architect_auth, "Cookie": cookie_header,
                     "Origin": "https://origem-estrangeira.urbana.test"},
            body_contains=["architect_reached"],
            label="POST painel/api/briefing/architect/.../delivery -> entrega preservada",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/api/briefing/architect/queue", 401, certificate,
            headers={"Authorization": "Bearer credencial-sintetica-invalida"},
            body_contains=['{"error":"architect_unauthorized"}'],
            label="GET painel/api/briefing/architect/queue com credencial invalida -> 401 preservado",
        )

        # LOGIN E SAIDA NA MESMA ORIGEM HTTPS, COOKIE E CACHE
        self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/panel/session", 403, certificate,
            headers={"Content-Type": "application/json"},
            body=API_LOGIN_BODY.encode("utf-8"),
            body_contains=['"origin_not_allowed"'],
            forbid_set_cookie=True,
            label="POST painel/api/panel/session sem Origin -> 403",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/panel/session", 403, certificate,
            headers={"Content-Type": "application/json", "Origin": "https://outro.urbana.test"},
            body=API_LOGIN_BODY.encode("utf-8"),
            body_contains=['"origin_not_allowed"'],
            forbid_set_cookie=True,
            label="POST painel/api/panel/session com Origin estrangeiro -> 403",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/panel/session", 403, certificate,
            headers={"Content-Type": "application/json", "Origin": "http://painel.urbana.test"},
            body=API_LOGIN_BODY.encode("utf-8"),
            body_contains=['"origin_not_allowed"'],
            forbid_set_cookie=True,
            label="POST painel/api/panel/session com Origin HTTP -> 403",
        )
        status, headers, set_cookies, body = self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/panel/session", 200, certificate,
            headers={"Content-Type": "application/json", "Origin": panel_origin},
            body=API_LOGIN_BODY.encode("utf-8"),
            body_contains=['"id":"conta-sintetica"', '"role":"CEO"'],
            label="POST painel/api/panel/session com Origin HTTPS -> login",
        )
        session_cookies = [value for value in set_cookies if value.startswith("__Host-urbana-operator=")]
        if len(session_cookies) != 1:
            raise RuntimeError("Login deveria devolver exatamente um cookie de sessao __Host-.")
        cookie_value = session_cookies[0]
        for attribute in ("Path=/", "Secure", "HttpOnly", "SameSite=Strict"):
            if attribute not in cookie_value:
                raise RuntimeError(f"Cookie de sessao sem atributo obrigatorio {attribute}.")
        if "Domain=" in cookie_value or "domain=" in cookie_value:
            raise RuntimeError("Cookie de sessao nao pode ter Domain.")
        if session_cookies[0].split("=", 1)[1].split(";", 1)[0] != session_token:
            raise RuntimeError("Cookie de sessao nao corresponde ao valor emitido pela API simulada.")
        CHECKS.ok("Cookie __Host-urbana-operator com Path=/, Secure, HttpOnly, SameSite=Strict e sem Domain")
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/api/panel/session", 200, certificate,
            headers={"Cookie": cookie_header},
            body_contains=['"id":"conta-sintetica"'],
            label="GET painel/api/panel/session com cookie -> sessao atual",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/api/panel/session", 401, certificate,
            body_contains=['{"error":"session_required"}'],
            label="GET painel/api/panel/session sem cookie -> 401 preservado",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/api/panel/session", 401, certificate,
            headers={"Cookie": "__Host-urbana-operator=valor-sintetico-invalido"},
            body_contains=['{"error":"session_required"}'],
            label="GET painel/api/panel/session com cookie invalido -> 401",
        )

        # ROTAS PERMITIDAS DA API DO OPERADOR
        allowed_routes = [
            ("GET", "/api/panel/accounts", None, True),
            ("POST", "/api/panel/accounts", None, True),
            ("GET", "/api/panel/accounts/conta-sintetica", None, True),
            ("POST", "/api/panel/accounts/conta-sintetica/access-reset", None, True),
            ("POST", "/api/panel/accounts/conta-sintetica/deactivate", None, True),
            ("POST", "/api/panel/accounts/conta-sintetica/reactivate", None, True),
            ("POST", "/api/panel/session/activity", None, True),
            ("POST", "/api/panel/session/password", None, True),
            ("POST", "/api/panel/session/first-access", None, False),
            ("GET", "/api/panel/conversations", None, True),
            ("GET", "/api/panel/conversations?estado=AGUARDANDO", None, True),
            ("GET", "/api/panel/conversations/poc%3Aana", None, True),
            ("POST", "/api/panel/conversations/poc%3Aana/assume", None, True),
            ("POST", "/api/panel/conversations/poc%3Aana/messages", "idem-sintetico-1", True),
            ("POST", "/api/panel/conversations/poc%3Aana/messages/reconcile", "idem-sintetico-3", True),
            ("POST", "/api/panel/conversations/poc%3Aana/ownership/urba", "idem-sintetico-2", True),
            ("POST", "/api/panel/conversations/poc%3Aana/release", None, True),
        ]
        for method, path, idempotency, with_cookie in allowed_routes:
            request_headers = {"Origin": panel_origin, "Authorization": "Bearer sintetico"}
            if with_cookie:
                request_headers["Cookie"] = cookie_header
            if idempotency:
                request_headers["Idempotency-Key"] = idempotency
            request_body = b"{}" if method == "POST" else None
            if method == "POST":
                request_headers["Content-Type"] = "application/json"
            status, headers, set_cookies, body = self.assert_panel_cache_headers(
                port, panel_host, method, path, 200, certificate,
                headers=request_headers, body=request_body,
                extra={"x-fixture-hit": "api", "x-operator-ui-hit": "operator-ui"},
                body_contains=["reached=api", f"method={method}", f"origin={panel_origin}",
                               "proto=https", "host=urbana-connect"],
                label=f"{method} painel{path} -> rota permitida encaminhada via operator-ui",
            )
            if idempotency and f"idempotency={idempotency}" not in body.decode("utf-8", errors="replace"):
                raise RuntimeError(f"{method} {path}: Idempotency-Key nao foi preservada.")
            if "?" in path and path.split("?", 1)[1] not in body.decode("utf-8", errors="replace"):
                raise RuntimeError(f"{method} {path}: query string nao foi preservada.")
            if not with_cookie and b"cookie=" in body:
                raise RuntimeError("first-access nao deveria depender de cookie de sessao.")

        # ROTAS DESCONHECIDAS, METODOS ERRADOS E OUTRAS APIS NEGADOS
        blocked_routes = [
            ("GET", "/api/panel"),
            ("GET", "/api/panel/"),
            ("GET", "/api/panel/session/"),
            ("GET", "/api/panel/desconhecido"),
            ("GET", "/api/panel/session/desconhecido"),
            ("GET", "/api/panel/accounts/conta-sintetica/desconhecido"),
            ("POST", "/api/panel/accounts/conta-sintetica/delete-all"),
            ("GET", "/api/panel/accounts/conta-sintetica/deactivate"),
            ("PUT", "/api/panel/session"),
            ("DELETE", "/api/panel/accounts"),
            ("PATCH", "/api/panel/accounts/conta-sintetica"),
            ("POST", "/api/panel/conversations"),
            ("DELETE", "/api/panel/conversations/poc:ana"),
            ("GET", "/api/panel/conversations/poc:ana/messages"),
            ("POST", "/api/panel/conversations/poc:ana/messages/extra"),
            ("GET", "/api/panel/conversations/poc:ana/messages/reconcile"),
            ("POST", "/api/panel/conversations/poc:ana/messages/reconcile/extra"),
            ("POST", "/api/panel/conversations/poc:ana/messages/reconcile/"),
            ("GET", "/api/panel/conversations/poc:ana/release"),
            ("DELETE", "/api/panel/conversations/poc:ana/release"),
            ("POST", "/api/panel/conversations/poc:ana/release/extra"),
            ("POST", "/api/panel/conversations/poc:ana/release/"),
            ("POST", "/api/panel/conversations/a/b/release"),
            ("POST", "/api/panel/conversations/a/b/messages/reconcile"),
            ("GET", "/api/panel/conversations/a/b"),
            ("GET", "/api/v1/health"),
            ("GET", "/api/webhook"),
            ("POST", "/api/payments/asaas/webhook"),
            ("GET", "/actuator/health"),
            ("GET", "/api/briefing/retention/ops"),
            ("GET", "/api/poc/conversations/sintetico"),
            ("GET", "/briefing/sintetico"),
            ("GET", "/internal/poc/domain-tools/sintetico"),
            ("GET", "/pagamento/dados-fiscais/sintetico"),
            ("GET", "/painel-desconhecido"),
            ("GET", "/fora-da-lista"),
            ("GET", "/api/briefing/architect"),
            ("GET", "/__gateway/health"),
        ]
        for method, path in blocked_routes:
            request_headers = {"Origin": panel_origin, "Cookie": cookie_header,
                               "Authorization": architect_auth}
            request_body = b"{}" if method in {"POST", "PUT", "PATCH"} else None
            if request_body is not None:
                request_headers["Content-Type"] = "application/json"
            via_operator_ui = (path.startswith("/api/panel/")
                               and method in {"GET", "HEAD", "POST", "DELETE"})
            required = self.panel_headers()
            if via_operator_ui:
                required = {**required, "x-operator-ui-hit": "operator-ui"}
            status, headers, set_cookies, body = expect_https(
                port, panel_host, method, path, 404, certificate,
                headers=request_headers, body=request_body,
                required_headers=required,
                body_contains=['"error":"not_found"'],
                forbid_fixture_hits={"api", "panel"} if via_operator_ui
                else {"api", "panel", "operator-ui"},
                label=f"{method} painel{path} -> 404 rota desconhecida ou negada",
            )
            if b"reached=api" in body or b"panel_reached" in body:
                raise RuntimeError(f"{method} {path}: rota bloqueada alcancou upstream.")

        # A API DIRETA DO OPERADOR NAO EXISTE MAIS NO GATEWAY: SO /api/panel/* PARA O OPERATOR-UI
        for method, path in (
            ("GET", "/api/operator"),
            ("GET", "/api/operator/"),
            ("GET", "/api/operator/session"),
            ("POST", "/api/operator/session"),
            ("DELETE", "/api/operator/session"),
            ("GET", "/api/operator/accounts"),
            ("POST", "/api/operator/accounts"),
            ("GET", "/api/operator/conversations"),
            ("POST", "/api/operator/conversations/poc:ana/messages"),
        ):
            request_headers = {"Origin": panel_origin, "Cookie": cookie_header,
                               "Authorization": architect_auth}
            request_body = b"{}" if method in {"POST", "DELETE"} else None
            if request_body is not None:
                request_headers["Content-Type"] = "application/json"
            expect_https(
                port, panel_host, method, path, 404, certificate,
                headers=request_headers, body=request_body,
                required_headers=self.panel_headers(),
                body_contains=['"error":"not_found"'],
                forbid_fixture_hits={"api", "panel", "operator-ui", "site"},
                label=f"{method} painel{path} -> 404 direto bloqueado no gateway",
            )

        # METODO DELETE LOGOUT E SAIDA
        self.assert_panel_cache_headers(
            port, panel_host, "DELETE", "/api/panel/session", 403, certificate,
            headers={"Origin": "https://outro.urbana.test", "Cookie": cookie_header},
            body_contains=['"origin_not_allowed"'],
            label="DELETE painel/api/panel/session com Origin estrangeiro -> 403",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "DELETE", "/api/panel/session", 401, certificate,
            headers={"Origin": panel_origin},
            body_contains=['"session_required"'],
            label="DELETE painel/api/panel/session sem cookie -> 401",
        )
        status, headers, set_cookies, body = self.assert_panel_cache_headers(
            port, panel_host, "DELETE", "/api/panel/session", 204, certificate,
            headers={"Origin": panel_origin, "Cookie": cookie_header},
            label="DELETE painel/api/panel/session com Origin e cookie -> saida",
        )
        removal = [value for value in set_cookies if value.startswith("__Host-urbana-operator=")]
        if not removal or "Max-Age=0" not in removal[0] or "Path=/" not in removal[0] \
                or "Secure" not in removal[0] or "HttpOnly" not in removal[0] \
                or "SameSite=Strict" not in removal[0] or "Domain=" in removal[0]:
            raise RuntimeError("Saida deveria apagar o cookie __Host- com Max-Age=0 e atributos seguros.")
        CHECKS.ok("Saida apaga __Host-urbana-operator com Max-Age=0 e atributos seguros")

        # HOST ERRADO NAO ALCANCA O GATEWAY
        for method, path in (
            ("GET", "/api/panel/session"),
            ("GET", "/painel"),
            ("GET", "/assets/app.js"),
            ("GET", "/api/briefing/architect/queue"),
        ):
            expect_https(
                port, "invasor.urbana.test", method, path, 404, certificate,
                headers={"Origin": panel_origin, "Cookie": cookie_header,
                         "Authorization": architect_auth},
                required_headers=self.panel_headers(),
                body_contains=['"error":"not_found"'],
                forbid_fixture_hits={"api", "panel", "operator-ui", "site"},
                label=f"{method} host estranho{path} no gateway -> 404",
            )
        expect_https(
            port, "app-hml.urbana.test", "POST", "/api/panel/session", 404, certificate,
            headers={"Origin": panel_origin, "Cookie": cookie_header,
                     "Content-Type": "application/json"},
            body=API_LOGIN_BODY.encode("utf-8"),
            forbid_fixture_hits={"api", "panel", "operator-ui"},
            label="Sessao nao funciona pelo host publico app-hml -> 404",
        )

        # API INDISPONIVEL: ERRO EXPLICITO, SEM TROCA DE DESTINO E SEM FALLBACK
        docker("stop", self.container_names["api"])
        status, headers, set_cookies, body = self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/panel/session", 503, certificate,
            headers={"Content-Type": "application/json", "Origin": panel_origin},
            body=API_LOGIN_BODY.encode("utf-8"),
            body_contains=['"error":"operator_unavailable"'],
            body_absent=["app-hml", "session_token", "Set-Cookie", "panel_reached"],
            forbid_set_cookie=True,
            forbidden_headers=["location"],
            extra={"x-operator-ui-hit": "operator-ui"},
            label="POST painel/api/panel/session com API parada -> 503 explicito sem fallback",
        )
        expect_https(
            port, panel_host, "GET", "/painel", 302, certificate,
            required_headers={**self.panel_headers(),
                              "strict-transport-security": "max-age="},
            location=f"https://{panel_host}/login?",
            label="GET painel/painel com API parada -> redirecionamento continua disponivel",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/login", 200, certificate,
            body_contains=["operator_ui_page uri=/login"],
            extra={"x-operator-ui-hit": "operator-ui"},
            label="GET painel/login com API parada -> login 200 no operator-ui",
        )
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/api/panel/session", 503, certificate,
            headers={"Cookie": cookie_header},
            body_contains=['"error":"operator_unavailable"'],
            extra={"x-operator-ui-hit": "operator-ui"},
            label="GET painel/api/panel/session com API parada -> 503 explicito",
        )
        docker("start", self.container_names["api"])
        deadline = monotonic() + 15
        recovered = False
        while monotonic() < deadline:
            try:
                status, _, _, _ = https_request(
                    port, panel_host, "POST", "/api/panel/session", certificate,
                    headers={"Content-Type": "application/json", "Origin": panel_origin},
                    body=API_LOGIN_BODY.encode("utf-8"),
                )
                if status == 200:
                    recovered = True
                    break
            except (OSError, ssl.SSLError, http.client.HTTPException):
                pass
            sleep(0.25)
        if not recovered:
            raise RuntimeError("A API simulada nao voltou a responder apos retomar o container.")
        self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/panel/session", 200, certificate,
            headers={"Content-Type": "application/json", "Origin": panel_origin},
            body=API_LOGIN_BODY.encode("utf-8"),
            body_contains=['"id":"conta-sintetica"'],
            label="Login volta a funcionar no mesmo host apos retomar a API",
        )

        # GATEWAY INDISPONIVEL: BORDA EXPLICITA
        docker("stop", self.container_names["gateway"])
        self.assert_panel_cache_headers(
            port, panel_host, "POST", "/api/panel/session", 502, certificate,
            headers={"Content-Type": "application/json", "Origin": panel_origin},
            body=API_LOGIN_BODY.encode("utf-8"),
            body_contains=['"error":"panel_gateway_unavailable"', '"environment":"homologation"'],
            forbid_set_cookie=True,
            label="POST painel com gateway parado -> 502 explicito sem troca de destino",
        )
        docker("start", self.container_names["gateway"])
        deadline = monotonic() + 10
        while monotonic() < deadline:
            try:
                status, _, _, _ = https_request(port, panel_host, "GET", "/login", certificate)
                if status == 200:
                    break
            except (OSError, ssl.SSLError, http.client.HTTPException):
                pass
            sleep(0.25)
        self.assert_panel_cache_headers(
            port, panel_host, "GET", "/login", 200, certificate,
            body_contains=["operator_ui_page uri=/login"],
            extra={"x-operator-ui-hit": "operator-ui"},
            label="GET painel/login apos retomar o gateway -> restaurado no operator-ui",
        )

        self.validate_isolation(port)

    def inspect(self, service):
        return json.loads(docker("inspect", self.container_names[service]))[0]

    def validate_isolation(self, port):
        expected_networks = {
            "api": {self.delivery_network},
            "panel": {self.delivery_network},
            "operator-ui": {self.delivery_network},
            "gateway": {self.edge_network, self.delivery_network},
            "receiver": {self.edge_network, self.delivery_network},
            "site": {self.front_network},
            "edge": {self.front_network, self.edge_network},
        }
        for service, networks in expected_networks.items():
            info = self.inspect(service)
            actual = set(info["NetworkSettings"]["Networks"])
            if actual != networks:
                raise RuntimeError(f"{service} esta conectado a redes inesperadas: {sorted(actual)}.")
            bindings = {
                key: value for key, value in
                (info.get("HostConfig", {}).get("PortBindings") or {}).items() if value
            }
            if service == "edge":
                if list(bindings) != ["443/tcp"]:
                    raise RuntimeError(f"Borda publicou portas inesperadas: {bindings}.")
                if len(bindings["443/tcp"]) != 1 or bindings["443/tcp"][0].get("HostIp") != "127.0.0.1":
                    raise RuntimeError("Borda precisa escutar somente em 127.0.0.1.")
            elif bindings:
                raise RuntimeError(f"{service} publicou portas no host: {bindings}.")
        CHECKS.ok("Redes e portas isoladas: painel/API so na entrega interna; borda so no loopback")
        for network in (self.edge_network, self.delivery_network):
            internal = docker("network", "inspect", network, "--format", "{{.Internal}}")
            if internal != "true":
                raise RuntimeError(f"Rede {network} deveria ser interna.")
        CHECKS.ok("Redes de borda interna e entrega sao internas")
        for service, names, should_resolve in (
            ("edge", ("panel", "urbana-connect", "operator-ui"), False),
            ("gateway", ("panel", "urbana-connect", "operator-ui"), True),
            ("panel", ("urbana-connect",), True),
            ("site", ("panel-gateway", "operator-ui", "api"), False),
        ):
            for name in names:
                result = docker_capture("exec", self.container_names[service], "nslookup", name)
                resolved = result.returncode == 0
                if resolved != should_resolve:
                    raise RuntimeError(
                        f"Resolucao DNS inesperada de {name} em {service}: resolved={resolved}."
                    )
        CHECKS.ok("Borda nao resolve painel/API; gateway e painel alcancam o Connect interno")
        api_info = self.inspect("api")
        api_ip = next(iter(api_info["NetworkSettings"]["Networks"].values()))["IPAddress"]
        if not api_ip:
            raise RuntimeError("API simulada sem IP na rede interna.")
        result = docker_capture(
            "exec", self.container_names["edge"], "sh", "-c",
            f"wget -T 2 -q -O /dev/null http://{api_ip}:8081/__health",
        )
        if result.returncode == 0:
            raise RuntimeError("A borda alcancou diretamente a API interna fora do gateway.")
        CHECKS.ok("Borda nao alcanca a API interna diretamente (sem rota para a entrega)")
        health = docker_capture(
            "exec", self.container_names["gateway"], "wget", "-q", "-O", "-",
            "http://127.0.0.1:8082/__gateway/health",
        )
        if health.returncode != 0 or health.stdout.strip() != "ok":
            raise RuntimeError("Sonda local do gateway nao respondeu ok.")
        CHECKS.ok("Sonda local do gateway responde apenas no loopback do container")
        edge_bindings = (self.inspect("edge")["NetworkSettings"].get("Ports") or {}).get("443/tcp") or []
        if len(edge_bindings) != 1 or edge_bindings[0].get("HostIp") != "127.0.0.1":
            raise RuntimeError("Borda do ensaio precisa permanecer apenas no loopback.")

    def cleanup(self):
        if not self.created:
            for network in reversed(self.networks):
                docker("network", "rm", network, check=False)
            return
        for service in ("edge", "gateway", "receiver", "api", "panel", "operator-ui", "site"):
            name = self.container_names.get(service)
            if name:
                docker("rm", "-f", "-v", name, check=False)
        for network in reversed(self.networks):
            docker("network", "rm", network, check=False)
        leftover = docker_capture(
            "ps", "-a", "--filter", f"name={self.prefix}", "--format", "{{.Names}}"
        ).stdout.strip()
        leftover_networks = docker_capture(
            "network", "ls", "--filter", f"name={self.prefix}", "--format", "{{.Name}}"
        ).stdout.strip()
        if leftover or leftover_networks:
            raise RuntimeError("Recursos efemeros do ensaio nao foram removidos.")
        CHECKS.ok("Recursos efemeros do ensaio removidos")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--local-caddy-image", required=True,
        help="Imagem oficial do Caddy ja presente no cache local do Docker",
    )
    options = parser.parse_args()
    Rehearsal(options).run()


if __name__ == "__main__":
    main()
