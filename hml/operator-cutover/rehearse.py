#!/usr/bin/env python3
"""Ensaia localmente a troca controlada do operador e a reversao (I04/#26).

Usa somente Docker local por socket Unix, nomes .test, CA interna do Caddy e
upstreams simulados (inclusive a API local FixtureApi.java). Nao puxa imagens,
nao altera DNS, /etc/hosts, VPS, proxy compartilhado ou servicos reais, nao usa
credenciais reais e nao imprime tokens, cookies ou dados pessoais.
"""

import argparse
import atexit
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic, sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
CONNECT_COMPOSE = REPO / "hml" / "compose.yaml"
ASAAS_COMPOSE = REPO / "hml" / "asaas" / "compose.asaas.yaml"
RECONCILE_COMPOSE = ROOT / "compose.reconcile.yaml"
CUTOVER_ENV_TEMPLATE = ROOT / "cutover.env.example"
RECEIVER_CADDYFILE = REPO / "hml" / "asaas" / "Caddyfile.asaas"
GATEWAY_CADDYFILE = REPO / "hml" / "asaas" / "Caddyfile.panel-gateway"
PANEL_EDGE_CADDYFILE = REPO / "hml" / "panel-hml" / "Caddyfile.panel"
STACK_ENV_TEMPLATE = REPO / "hml" / "stack.env.example"
FIXTURE_JAVA = ROOT / "FixtureApi.java"

PANEL_HOST_TEST = "painel.urbana.test"
APP_HOST_TEST = "app-hml.urbana.test"
PUBLIC_HOST_TEST = "publico.urbana.test"
INTRUDER_HOST_TEST = "invasor.urbana.test"
DEFAULT_PANEL_HOST = "painel.urbanadobrasil.com"
HOST_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
DIGEST_PATTERN = re.compile(r"@sha256:[0-9a-f]{64}$")
EXPECTED_CUTOVER_ENV_KEYS = {
    "PANEL_HOST", "OPERATOR_LEGACY_RECONCILIATION_TOKEN",
    "OPERATOR_LEGACY_RECONCILIATION_PRINCIPAL_ID",
}
LOGIN_BODY = '{"email":"ceo@urbana.test","password":"nao-e-segredo-real"}'
ATTENDANT_LOGIN_BODY = '{"email":"atendente@urbana.test","password":"nao-e-segredo-real"}'
MESSAGE_TEXT = "resposta-sintetica-do-ensaio"
HISTORY_TEXT = "historico-sintetico-preservado"
CREATED_ACCOUNT_EMAIL = "reforco@urbana.test"
RECONCILE_PATH = "/api/operator/admin/legacy-attendance/reconcile"


class Checks:
    def __init__(self):
        self.count = 0

    def ok(self, message):
        self.count += 1
        print(f"PASS {message}", flush=True)


CHECKS = Checks()


_PROCESS_HOME = mkdtemp(prefix="urbana-cutover-process-")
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


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def local_image_reference(name):
    try:
        info = json.loads(docker("image", "inspect", name))[0]
    except RuntimeError:
        raise RuntimeError(
            f"Imagem local ausente: {name}. Carregue-a antes do ensaio; o ensaio nao puxa imagens."
        ) from None
    digests = [entry for entry in (info.get("RepoDigests") or [])
               if re.search(r"@sha256:[0-9a-f]{64}$", entry)]
    if not digests:
        raise RuntimeError(f"Imagem local sem referencia de repositorio por digest: {name}.")
    reference = sorted(digests)[0]
    resolved = json.loads(docker("image", "inspect", reference))[0]["Id"]
    if resolved != info["Id"]:
        raise RuntimeError(f"Digest divergente para a imagem local {name}.")
    return reference, info["Id"]


def validate_templates():
    values = parse_env(CUTOVER_ENV_TEMPLATE)
    if set(values) != EXPECTED_CUTOVER_ENV_KEYS:
        raise RuntimeError(f"Variaveis inesperadas em {CUTOVER_ENV_TEMPLATE.name}.")
    if any(values.values()):
        raise RuntimeError(f"{CUTOVER_ENV_TEMPLATE.name} nao pode conter valores preenchidos.")
    stack_template = STACK_ENV_TEMPLATE.read_text(encoding="utf-8")
    if not re.search(r"(?m)^PANEL_HOST=" + re.escape(DEFAULT_PANEL_HOST) + r"$", stack_template):
        raise RuntimeError("stack.env.example precisa documentar PANEL_HOST.")
    if re.search(r"(?m)^OPERATOR_PANEL_API_TOKEN=", stack_template):
        raise RuntimeError("stack.env.example nao pode reintroduzir o token comum legado.")
    for forbidden in ("BEGIN PRIVATE KEY", "ghp_", "sk-or-", "aact_hmlg"):
        if forbidden in stack_template or forbidden in CUTOVER_ENV_TEMPLATE.read_text(encoding="utf-8"):
            raise RuntimeError("Arquivo de exemplo contem valor semelhante a segredo.")
    if "OPERATOR_PANEL_API_TOKEN" not in "".join(CUTOVER_ENV_TEMPLATE.read_text(encoding="utf-8").split()):
        # O comentario do modelo deve lembrar que o token legado foi retirado.
        raise RuntimeError("Modelo de ambiente deve documentar a retirada do token comum.")
    CHECKS.ok("modelos de ambiente sem segredos e sem token comum legado")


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
        "SCHEDULING_BOOKING_URL": "https://calendar.app.google/exemplo",
        "HML_PANEL_GATEWAY_CONFIG_SHA256": "d" * 64,
        "PANEL_HOST": panel_host or DEFAULT_PANEL_HOST,
    }
    return values


def validate_compose(workspace):
    main_env = workspace / "stack-main.env"
    write_env(main_env, synthetic_stack_env(PANEL_HOST_TEST))
    rendered = json.loads(compose(
        "urbana-cutover-config", [CONNECT_COMPOSE, ASAAS_COMPOSE], main_env,
        "config", "--format", "json", workdir=REPO / "hml",
    ))
    services = rendered["services"]
    for required in ("api", "mongodb", "panel", "panel-gateway", "asaas-webhook"):
        if required not in services:
            raise RuntimeError(f"Compose principal sem servico {required}.")
    api_env = services["api"].get("environment") or {}
    expected = {
        "OPERATOR_IDENTITY_ENABLED": "true",
        "OPERATOR_IDENTITY_ORIGIN": f"https://{PANEL_HOST_TEST}",
        "OPERATOR_PANEL_BASE_URL": f"https://{PANEL_HOST_TEST}",
        "OPERATOR_PANEL_ENABLED": "false",
        "HERMES_CHANNEL_ENABLED": "true",
        "HERMES_POC_ENABLED": "false",
        "PAYMENTS_POC_API_ENABLED": "false",
        "OPERATOR_LEGACY_RECONCILIATION_ENABLED": "false",
    }
    for key, value in expected.items():
        if str(api_env.get(key, "")).lower() != value:
            raise RuntimeError(f"Compose principal: {key} esperado {value!r}.")
    if str(api_env.get("OPERATOR_PANEL_API_TOKEN", "")) != "":
        raise RuntimeError("Compose principal: token comum do painel deve estar vazio.")
    if str(api_env.get("OPERATOR_LEGACY_RECONCILIATION_TOKEN", "")) != "":
        raise RuntimeError("Compose principal: token de conciliacao deve estar vazio fora da janela.")
    receiver_env = services["asaas-webhook"].get("environment") or {}
    if receiver_env.get("PANEL_HOST") != PANEL_HOST_TEST:
        raise RuntimeError("Compose principal: receptor sem PANEL_HOST conferido.")
    published = [(name, port) for name, service in services.items()
                 for port in (service.get("ports") or [])]
    if len(published) != 1 or published[0][0] != "api":
        raise RuntimeError(f"Compose principal: publicacao inesperada de portas: {published}")
    port = published[0][1]
    if port.get("host_ip") != "127.0.0.1" or str(port.get("published")) != "18081":
        raise RuntimeError("Compose principal: API deve ficar apenas no loopback.")
    CHECKS.ok("Compose principal: legado/simulacao/token comum desligados e identidade ativa")

    reconcile_token = secrets.token_hex(32)
    reconcile_env = synthetic_stack_env(PANEL_HOST_TEST)
    reconcile_env["OPERATOR_LEGACY_RECONCILIATION_TOKEN"] = reconcile_token
    reconcile_file = workspace / "stack-reconcile.env"
    write_env(reconcile_file, reconcile_env)
    reconciled = json.loads(compose(
        "urbana-cutover-config-reconcile",
        [CONNECT_COMPOSE, ASAAS_COMPOSE, RECONCILE_COMPOSE], reconcile_file,
        "config", "--format", "json", workdir=REPO / "hml",
    ))
    rec_api_env = reconciled["services"]["api"].get("environment") or {}
    if str(rec_api_env.get("OPERATOR_LEGACY_RECONCILIATION_ENABLED", "")).lower() != "true":
        raise RuntimeError("Overlay de conciliacao nao ligou o endpoint administrativo.")
    if rec_api_env.get("OPERATOR_LEGACY_RECONCILIATION_TOKEN") != reconcile_token:
        raise RuntimeError("Overlay de conciliacao nao injetou o token proprio.")
    if rec_api_env.get("OPERATOR_LEGACY_RECONCILIATION_PRINCIPAL_ID") != "legacy-reconciliation":
        raise RuntimeError("Overlay de conciliacao sem principal padrao.")
    if str(rec_api_env.get("OPERATOR_PANEL_ENABLED", "")).lower() != "false" \
            or str(rec_api_env.get("HERMES_POC_ENABLED", "")).lower() != "false":
        raise RuntimeError("Overlay de conciliacao reabriu painel legado ou simulacao.")
    if set(reconciled["services"]) != set(services):
        raise RuntimeError("Overlay de conciliacao alterou o conjunto de servicos.")
    missing_token = synthetic_stack_env(PANEL_HOST_TEST)
    missing_env = workspace / "stack-reconcile-missing.env"
    write_env(missing_env, missing_token)
    result = subprocess.run([
        "docker", "compose", "--project-name", "urbana-cutover-config-missing",
        "--project-directory", str(REPO / "hml"), "--env-file", str(missing_env),
        "--file", str(CONNECT_COMPOSE), "--file", str(ASAAS_COMPOSE),
        "--file", str(RECONCILE_COMPOSE), "config", "--quiet",
    ], capture_output=True, text=True, env=PROCESS_ENV)
    if result.returncode == 0:
        raise RuntimeError("Overlay de conciliacao aceitou configuracao sem token proprio.")
    CHECKS.ok("Compose da janela: conciliacao default-off, overlay exige token proprio")
    return reconcile_token


def validate_caddy(workspace, caddy_ref):
    env_file = workspace / "caddy-env"
    write_env(env_file, {"PANEL_HOST": PANEL_HOST_TEST})
    version = run([
        "docker", "run", "--rm", "--pull", "never", "--network", "none",
        "--entrypoint", "caddy", caddy_ref, "version",
    ]).splitlines()[0]
    for label, source, name in (
        ("gateway interno", GATEWAY_CADDYFILE, "Caddyfile.panel-gateway"),
        ("receptor existente", RECEIVER_CADDYFILE, "Caddyfile.asaas"),
    ):
        target = workspace / name
        shutil.copy2(source, target)
        docker(
            "run", "--rm", "--pull", "never", "--network", "none",
            "-v", f"{workspace}:/etc/caddy:ro", "--env-file", str(env_file),
            "--entrypoint", "caddy", caddy_ref,
            "validate", "--config", f"/etc/caddy/{name}", "--adapter", "caddyfile",
        )
        CHECKS.ok(f"Caddy {label} validado ({version})")
    wrapper = workspace / "edge-validate.Caddyfile"
    shutil.copy2(PANEL_EDGE_CADDYFILE, workspace / "Caddyfile.panel")
    wrapper.write_text(
        "{\n\tadmin off\n\tlocal_certs\n\tauto_https disable_redirects\n}\n"
        "import /etc/caddy/Caddyfile.panel\n",
        encoding="utf-8",
    )
    docker(
        "run", "--rm", "--pull", "never", "--network", "none",
        "-v", f"{workspace}:/etc/caddy:ro", "--env-file", str(env_file),
        "--entrypoint", "caddy", caddy_ref,
        "validate", "--config", "/etc/caddy/edge-validate.Caddyfile", "--adapter", "caddyfile",
    )
    CHECKS.ok(f"Caddy borda do painel validado ({version})")
    return version


def local_https_connection(host, port, context=None):
    class LocalHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            raw = socket.create_connection(("127.0.0.1", self.port), self.timeout)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)

    return LocalHTTPSConnection(host, port, context=context, timeout=8)


def https_request(port, host, method, path, ca_file, *, headers=None, body=None):
    context = ssl.create_default_context(cafile=str(ca_file))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = local_https_connection(host, port, context)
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
                 forbid_set_cookie=False, forbid_fixture_hits=None, location=None, location_prefix=None,
                 label=None):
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
    if location_prefix is not None and not response_headers.get("location", "").startswith(location_prefix):
        raise RuntimeError(f"{label}: Location fora do prefixo esperado.")
    text = payload.decode("utf-8", errors="replace")
    for snippet in body_contains or []:
        if snippet not in text:
            raise RuntimeError(f"{label}: corpo sem o trecho esperado.")
    for snippet in body_absent or []:
        if snippet in text:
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


def panel_headers():
    return {
        "cache-control": "private, no-store",
        "x-urbana-environment": "homologation",
        "x-robots-tag": "noindex",
        "referrer-policy": "no-referrer",
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
    }


def receiver_headers():
    return {"cache-control": "private, no-store", "x-robots-tag": "noindex"}


def previous_receiver_text(actual_text):
    lines = actual_text.splitlines(keepends=True)
    output = []
    skipping = False
    for line in lines:
        if "BEGIN legacy operator entry redirect" in line:
            skipping = True
            continue
        if "END legacy operator entry redirect" in line:
            skipping = False
            continue
        if not skipping:
            output.append(line)
    result = "".join(output)
    if "@legacy_operator_entry" in result or "handle @app_panel" not in result:
        raise RuntimeError("Nao foi possivel derivar a configuracao anterior de rotas.")
    return result


def legacy_receiver_text():
    return """\
{
	admin off
	auto_https off
}

:8080 {
	@legacy_painel {
		path /painel /painel/
	}
	handle @legacy_painel {
		reverse_proxy legacy-panel:8080
	}

	@legacy_api {
		path /api/operator /api/operator/*
	}
	handle @legacy_api {
		reverse_proxy api:8081
	}

	@asaas {
		method POST
		path /api/payments/asaas/webhook
	}
	handle @asaas {
		reverse_proxy api:8081
	}

	@meta_verify {
		method GET
		path /api/webhook
	}
	handle @meta_verify {
		reverse_proxy api:8081
	}

	@meta_event {
		method POST
		path /api/webhook
	}
	handle @meta_event {
		reverse_proxy api:8081
	}

	@app_pages {
		path /pagamento/dados-fiscais/* /fiscal-assets/* /briefing/* /briefing-assets/* /consentimento-menores/* /consentimento-assets/* /termos/*
	}
	handle @app_pages {
		reverse_proxy api:8081
	}

	@app_panel {
		path /painel/revisao /painel/revisao/* /assets/* /api/briefing/architect/*
	}
	handle @app_panel {
		header Cache-Control "private, no-store"
		header X-Robots-Tag "noindex, nofollow, noarchive"
		reverse_proxy panel:8080
	}

	handle {
		respond 404
	}
}
"""


def edge_wrapper(include_panel=True):
    panel = "import /etc/caddy/Caddyfile.panel\n\n" if include_panel else ""
    return f"""\
{{
	local_certs
	auto_https disable_redirects
}}
{panel}{PUBLIC_HOST_TEST} {{
	reverse_proxy site-public:8080
}}

{APP_HOST_TEST} {{
	reverse_proxy asaas-webhook:8080
}}

{INTRUDER_HOST_TEST} {{
	reverse_proxy panel-gateway:8080
}}
"""


def broken_edge_wrapper():
    return f"""\
{{
	local_certs
	auto_https disable_redirects
}}
{PUBLIC_HOST_TEST} {{
	reverse_proxy site-public:8080
}}

{APP_HOST_TEST} {{
	reverse_proxy asaas-webhook:8080
}}

{PANEL_HOST_TEST} {{
	reverse_proxy site-public:8080
}}

{INTRUDER_HOST_TEST} {{
	reverse_proxy panel-gateway:8080
}}
"""


def write_fixture_caddyfiles(workspace, architect_token):
    caddy = workspace / "caddy"
    caddy.mkdir()
    shutil.copy2(PANEL_EDGE_CADDYFILE, caddy / "Caddyfile.panel")
    (caddy / "panel-fixture.Caddyfile").write_text(f"""\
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
""", encoding="utf-8")
    (caddy / "operator-ui-fixture.Caddyfile").write_text("""\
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
""", encoding="utf-8")
    (caddy / "legacy-panel.Caddyfile").write_text("""\
{
	admin off
	auto_https off
}

:8080 {
	route {
		@old {
			path /painel /painel/ /painel/*
		}
		respond @old "legacy_panel_served" 200
		respond "legacy_unknown" 404
	}
}
""", encoding="utf-8")
    (caddy / "site-fixture.Caddyfile").write_text("""\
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
""", encoding="utf-8")
    (caddy / "Caddyfile").write_text(edge_wrapper(False), encoding="utf-8")
    for path in caddy.iterdir():
        path.chmod(0o644)


def wait_for_http(port, host, path, ca_file, expected=200, timeout=25):
    deadline = monotonic() + timeout
    last_error = None
    while monotonic() < deadline:
        try:
            status, _, _, _ = https_request(port, host, "GET", path, ca_file)
            if status == expected:
                return
            last_error = f"HTTP {status}"
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            last_error = type(error).__name__
        sleep(0.25)
    raise RuntimeError(f"Timeout aguardando https://{host}{path}: {last_error}")


class Rehearsal:
    def __init__(self, options):
        self.options = options
        self.caddy_ref = None
        self.caddy_id = None
        self.java_ref = None
        self.java_id = None
        self.prefix = f"urbana-cutover-{uuid4().hex[:8]}"
        self.front = f"{self.prefix}-front"
        self.edge_network = f"{self.prefix}-edge"
        self.delivery = f"{self.prefix}-delivery"
        self.names = {}
        self.networks = []
        self.created = False
        self.workspace = None
        self.port = None
        self.certificate = None
        self.architect_token = secrets.token_hex(32)
        self.legacy_token = secrets.token_hex(32)
        self.reconcile_token = secrets.token_hex(32)
        self.poc_token = secrets.token_hex(32)
        self.started_at = None
        self.versions = {}

    def name(self, service):
        return f"{self.prefix}-{service}"

    def check_local_docker(self):
        context = docker("context", "show")
        endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith("unix://") or os.environ.get("DOCKER_HOST"):
            raise SystemExit("Use um contexto Docker local por socket Unix com DOCKER_HOST unset.")
        self.caddy_ref, self.caddy_id = local_image_reference(self.options.local_caddy_image)
        self.java_ref, self.java_id = local_image_reference(self.options.local_java_image)
        self.versions["docker"] = run(["docker", "version", "--format", "{{.Server.Version}}"])
        self.versions["compose"] = run(["docker", "compose", "version", "--short"])
        self.versions["caddy"] = self.caddy_ref
        self.versions["fixtureJava"] = self.java_ref
        print(f"Caddy local: {self.caddy_ref}", flush=True)
        print(f"Fixture Java local: {self.java_ref}", flush=True)

    def write_fixture_config(self, workspace):
        fixture_dir = workspace / "fixture"
        fixture_dir.mkdir()
        config = {
            "origin": f"https://{PANEL_HOST_TEST}",
            "legacyToken": self.legacy_token,
            "reconcileToken": self.reconcile_token,
            "sessionTokenCeo": secrets.token_hex(32),
            "sessionTokenAttendant": secrets.token_hex(32),
            "pocToken": self.poc_token,
        }
        config_file = fixture_dir / "fixture.properties"
        config_file.write_text("".join(f"{key}={value}\n" for key, value in config.items()),
                               encoding="utf-8")
        config_file.chmod(0o600)

    def create_networks(self):
        docker("network", "create", self.front)
        self.networks.append(self.front)
        docker("network", "create", "--internal", self.edge_network)
        self.networks.append(self.edge_network)
        docker("network", "create", "--internal", self.delivery)
        self.networks.append(self.delivery)

    def create_caddy_service(self, service, image, first_network, aliases, config_mount,
                             env_file=None, publish=None):
        container = self.name(service)
        args = ["create", "--pull", "never", "--name", container,
                "--network", first_network]
        for alias in aliases:
            args.extend(["--network-alias", alias])
        if publish:
            args.extend(["--publish", publish])
        args.extend(["--mount", config_mount])
        if env_file is not None:
            args.extend(["--env-file", str(env_file)])
        args.append(image)
        docker(*args)
        self.names[service] = container

    def connect_network(self, service, network, alias=None):
        command = ["network", "connect"]
        if alias:
            command.extend(["--alias", alias])
        command.extend([network, self.name(service)])
        docker(*command)

    def start_services(self, workspace):
        self.created = True
        self.create_networks()
        state_dir = workspace / "state"
        state_dir.mkdir()
        (state_dir / "mode.txt").write_text("legacy\n", encoding="utf-8")
        self.write_fixture_config(workspace)
        write_fixture_caddyfiles(workspace, self.architect_token)
        (workspace / "caddy" / "receiver-active.Caddyfile").write_text(
            legacy_receiver_text(), encoding="utf-8"
        )
        env_file = workspace / "caddy-env"
        write_env(env_file, {"PANEL_HOST": PANEL_HOST_TEST})

        api_container = self.name("api")
        docker(
            "create", "--pull", "never", "--name", api_container,
            "--network", self.delivery, "--network-alias", "api",
            "--network-alias", "urbana-connect", "--entrypoint", "java",
            "--mount", f"type=bind,src={FIXTURE_JAVA},dst=/fixture/FixtureApi.java,readonly",
            "--mount", f"type=bind,src={workspace / 'fixture' / 'fixture.properties'},dst=/fixture/fixture.properties,readonly",
            "--mount", f"type=bind,src={state_dir},dst=/state",
            self.java_ref, "/fixture/FixtureApi.java", "8081",
            "/fixture/fixture.properties", "/state/mode.txt", "/state/fixture.properties",
        )
        self.names["api"] = api_container
        self.create_caddy_service(
            "panel", self.caddy_ref, self.delivery, ["panel"],
            f"type=bind,src={workspace / 'caddy' / 'panel-fixture.Caddyfile'},dst=/etc/caddy/Caddyfile,readonly",
        )
        self.create_caddy_service(
            "legacy-panel", self.caddy_ref, self.delivery, ["legacy-panel"],
            f"type=bind,src={workspace / 'caddy' / 'legacy-panel.Caddyfile'},dst=/etc/caddy/Caddyfile,readonly",
        )
        self.create_caddy_service(
            "operator-ui", self.caddy_ref, self.delivery, ["operator-ui"],
            f"type=bind,src={workspace / 'caddy' / 'operator-ui-fixture.Caddyfile'},dst=/etc/caddy/Caddyfile,readonly",
        )
        self.create_caddy_service(
            "site", self.caddy_ref, self.front, ["site-public"],
            f"type=bind,src={workspace / 'caddy' / 'site-fixture.Caddyfile'},dst=/etc/caddy/Caddyfile,readonly",
        )
        self.create_caddy_service(
            "gateway", self.caddy_ref, self.edge_network, ["panel-gateway"],
            f"type=bind,src={GATEWAY_CADDYFILE},dst=/etc/caddy/Caddyfile,readonly",
            env_file=env_file,
        )
        self.connect_network("gateway", self.delivery, alias=None)
        self.create_caddy_service(
            "receiver", self.caddy_ref, self.edge_network, ["asaas-webhook"],
            f"type=bind,src={workspace / 'caddy' / 'receiver-active.Caddyfile'},dst=/etc/caddy/Caddyfile,readonly",
            env_file=env_file,
        )
        self.connect_network("receiver", self.delivery, alias=None)
        self.create_caddy_service(
            "edge", self.caddy_ref, self.front, [],
            f"type=bind,src={workspace / 'caddy'},dst=/etc/caddy,readonly",
            env_file=env_file, publish="127.0.0.1::443",
        )
        self.connect_network("edge", self.edge_network, alias=None)
        for service in ("api", "panel", "legacy-panel", "operator-ui", "site", "gateway", "receiver", "edge"):
            docker("start", self.names[service])
        self.port = self.wait_edge_port()
        self.certificate = self.wait_root_certificate(workspace)
        self.wait_https_ready()

    def wait_edge_port(self):
        deadline = monotonic() + 15
        bindings = []
        while monotonic() < deadline:
            info = json.loads(docker("inspect", self.name("edge")))[0]
            bindings = (info.get("NetworkSettings", {}).get("Ports") or {}).get("443/tcp") or []
            if info["State"]["Status"] == "running" and bindings:
                break
            if info["State"]["Status"] == "exited":
                logs = docker_capture("logs", self.name("edge"))
                raise RuntimeError(f"Borda local encerrou: {(logs.stderr or logs.stdout)[-300:]}")
            sleep(0.2)
        if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
            raise RuntimeError(f"Borda local precisa escutar apenas em 127.0.0.1: {bindings}")
        return int(docker("port", self.name("edge"), "443/tcp").rsplit(":", 1)[1])

    def wait_root_certificate(self, workspace):
        certificate = workspace / "caddy-root.crt"
        deadline = monotonic() + 20
        while monotonic() < deadline:
            result = subprocess.run(
                ["docker", "exec", self.name("edge"), "cat",
                 "/data/caddy/pki/authorities/local/root.crt"],
                capture_output=True, env=PROCESS_ENV,
            )
            if result.returncode == 0 and result.stdout:
                certificate.write_bytes(result.stdout)
                return certificate
            sleep(0.2)
        raise RuntimeError("Nao foi possivel obter o certificado local do Caddy do ensaio.")

    def wait_https_ready(self):
        wait_for_http(self.port, PUBLIC_HOST_TEST, "/", self.certificate)
        wait_for_http(self.port, APP_HOST_TEST, "/painel/revisao", self.certificate)

    def wait_fixture(self):
        deadline = monotonic() + 30
        while monotonic() < deadline:
            result = docker_capture(
                "exec", self.name("api"), "curl", "-sS", "--max-time", "3",
                "http://127.0.0.1:8081/__fixture/health",
            )
            if result.returncode == 0 and result.stdout.strip() == "ok":
                return
            sleep(0.25)
        raise RuntimeError("Fixture API local nao ficou pronta.")

    def wait_gateway(self):
        deadline = monotonic() + 15
        while monotonic() < deadline:
            result = docker_capture(
                "exec", self.name("gateway"), "wget", "-q", "-O", "-",
                "http://127.0.0.1:8082/__gateway/health",
            )
            if result.returncode == 0 and result.stdout.strip() == "ok":
                return
            sleep(0.25)
        raise RuntimeError("Gateway interno simulado nao ficou pronto.")

    def wait_receiver(self):
        deadline = monotonic() + 15
        while monotonic() < deadline:
            result = docker_capture(
                "exec", self.name("receiver"), "wget", "-q", "-O", "-",
                "http://127.0.0.1:8080/-/ready",
            )
            if result.returncode == 0:
                return
            sleep(0.25)
        raise RuntimeError("Receptor simulado nao ficou pronto.")

    def set_mode(self, workspace, mode):
        (workspace / "state" / "mode.txt").write_text(mode + "\n", encoding="utf-8")

    def switch_receiver(self, workspace, config_text):
        path = workspace / "caddy" / "receiver-active.Caddyfile"
        path.write_text(config_text, encoding="utf-8")
        path.chmod(0o644)
        container = self.name("receiver")
        docker("rm", "-f", "-v", container, check=False)
        env_file = workspace / "caddy-env"
        docker(
            "create", "--pull", "never", "--name", container,
            "--network", self.edge_network, "--network-alias", "asaas-webhook",
            "--mount", f"type=bind,src={path},dst=/etc/caddy/Caddyfile,readonly",
            "--env-file", str(env_file), self.caddy_ref,
        )
        self.names["receiver"] = container
        docker("network", "connect", self.delivery, container)
        docker("start", container)
        self.wait_receiver()

    def reload_edge(self, workspace, wrapper):
        path = workspace / "caddy" / "Caddyfile"
        path.write_text(wrapper, encoding="utf-8")
        path.chmod(0o644)
        docker("exec", self.name("edge"), "caddy", "validate",
               "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile")
        docker("exec", self.name("edge"), "caddy", "reload",
               "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile")
        self.wait_https_ready()

    def restart_api(self):
        docker("stop", "-t", "5", self.name("api"))
        docker("start", self.name("api"))
        self.wait_fixture()

    def fixture_state(self):
        result = run([
            "docker", "exec", self.name("api"), "curl", "-sS", "--max-time", "8",
            "http://127.0.0.1:8081/__fixture/state",
        ])
        return json.loads(result)

    def api_internal(self, method, path, headers=None, body=None):
        command = [
            "docker", "exec", self.name("api"), "curl", "-sS", "--max-time", "8",
            "-X", method,
        ]
        for key, value in (headers or {}).items():
            command.extend(["-H", f"{key}: {value}"])
        if body is not None:
            command.extend(["--data-binary", body])
        command.extend(["-w", "\n__STATUS__%{http_code}", f"http://127.0.0.1:8081{path}"])
        result = run(command)
        payload, status_text = result.rsplit("\n__STATUS__", 1)
        return int(status_text), payload

    def login(self, body, origin=None, label=None):
        headers = {"Content-Type": "application/json"}
        if origin is not None:
            headers["Origin"] = origin
        status, response_headers, set_cookies, payload = expect_https(
            self.port, PANEL_HOST_TEST, "POST", "/api/panel/session", 200 if origin ==
            f"https://{PANEL_HOST_TEST}" else 403, self.certificate,
            headers=headers, body=body.encode("utf-8"),
            body_contains=['"role"'] if origin == f"https://{PANEL_HOST_TEST}" else ['"origin_not_allowed"'],
            forbid_set_cookie=origin != f"https://{PANEL_HOST_TEST}",
            required_headers={"x-operator-ui-hit": "operator-ui"},
            label=label,
        )
        if origin != f"https://{PANEL_HOST_TEST}":
            return None, set_cookies, payload
        session_cookies = [value for value in set_cookies
                           if value.startswith("__Host-urbana-operator=")]
        if len(session_cookies) != 1:
            raise RuntimeError("Login deveria devolver um unico cookie de sessao __Host-.")
        cookie_value = session_cookies[0]
        for attribute in ("Path=/", "Secure", "HttpOnly", "SameSite=Strict"):
            if attribute not in cookie_value:
                raise RuntimeError(f"Cookie de sessao sem atributo obrigatorio {attribute}.")
        if "Domain=" in cookie_value or "domain=" in cookie_value:
            raise RuntimeError("Cookie de sessao nao pode ter Domain.")
        token = cookie_value.split("=", 1)[1].split(";", 1)[0]
        if not token:
            raise RuntimeError("Cookie de sessao sem valor.")
        return f"__Host-urbana-operator={token}", session_cookies, payload

    def assert_safety_gate(self, expected_old_painel, label, *, expect_failure=False):
        failures = []
        checks = [
            ("operator_ui_login", PANEL_HOST_TEST, "GET", "/login", 200, None),
            ("review", APP_HOST_TEST, "GET", "/painel/revisao", 200, None),
            ("deep_link", APP_HOST_TEST, "GET", "/painel/revisao/briefing-1/arquivos?x=1", 200, None),
            ("assets", APP_HOST_TEST, "GET", "/assets/app.js", 200, None),
            ("architect_ok", APP_HOST_TEST, "GET", "/api/briefing/architect/queue", 200,
             {"Authorization": f"Bearer {self.architect_token}"}),
            ("architect_bad", APP_HOST_TEST, "GET", "/api/briefing/architect/queue", 401,
             {"Authorization": "Bearer credencial-sintetica-invalida"}),
            ("meta_webhook", APP_HOST_TEST, "GET", "/api/webhook", 200, None),
            ("asaas_webhook", APP_HOST_TEST, "POST", "/api/payments/asaas/webhook", 200, None),
            ("client_page", APP_HOST_TEST, "GET", "/pagamento/dados-fiscais/sintetico", 200, None),
            ("old_operator_closed", APP_HOST_TEST, "GET", "/api/operator/conversations", 404, None),
            ("direct_operator_blocked", PANEL_HOST_TEST, "GET", "/api/operator/conversations", 404,
             {"Authorization": f"Bearer {self.legacy_token}"}),
            ("legacy_token_rejected", PANEL_HOST_TEST, "GET", "/api/panel/conversations", 401,
             {"Authorization": f"Bearer {self.legacy_token}"}),
            ("session_without_cookie", PANEL_HOST_TEST, "GET", "/api/panel/session", 401, None),
            ("wrong_origin_login", PANEL_HOST_TEST, "POST", "/api/panel/session", 403,
             {"Origin": "https://outro.urbana.test", "Content-Type": "application/json"}),
            ("gateway_wrong_host", INTRUDER_HOST_TEST, "GET", "/api/panel/session", 404, None),
            ("admin_not_public", PANEL_HOST_TEST, "POST", RECONCILE_PATH, 404,
             {"Authorization": f"Bearer {self.reconcile_token}"}),
        ]
        for name, host, method, path, expected, headers in checks:
            try:
                body = LOGIN_BODY.encode("utf-8") if method == "POST" and path == "/api/panel/session" else None
                status, _, _, _ = https_request(
                    self.port, host, method, path, self.certificate,
                    headers=headers, body=body,
                )
                if status != expected:
                    failures.append(f"{name}:HTTP{status}")
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                failures.append(f"{name}:{type(error).__name__}")
        try:
            status, headers, _, _ = https_request(
                self.port, PANEL_HOST_TEST, "GET", "/painel", self.certificate
            )
            if status != 302 or headers.get("location") != f"https://{PANEL_HOST_TEST}/login?":
                failures.append(f"panel_legacy_entry:HTTP{status}")
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            failures.append(f"panel_legacy_entry:{type(error).__name__}")
        try:
            if expected_old_painel == "redirect":
                status, headers, _, _ = https_request(
                    self.port, APP_HOST_TEST, "GET", "/painel?origem=ensaio", self.certificate
                )
                if status != 302 or headers.get("location") != f"https://{PANEL_HOST_TEST}/painel?origem=ensaio":
                    failures.append(f"old_painel_redirect:HTTP{status}")
            else:
                status, _, _, _ = https_request(
                    self.port, APP_HOST_TEST, "GET", "/painel", self.certificate
                )
                if status != 404:
                    failures.append(f"old_painel_blocked:HTTP{status}")
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            failures.append(f"old_painel:{type(error).__name__}")
        if expect_failure:
            if not failures:
                raise RuntimeError(f"{label}: falha simulada nao foi detectada pelos criterios.")
            CHECKS.ok(f"{label}: criterios de interrupcao detectaram {len(failures)} falha(s)")
        else:
            if failures:
                raise RuntimeError(f"{label}: criterios de interrupcao acionados: {failures}")
            CHECKS.ok(f"{label}: criterios objetivos de autorizacao, destino e revisao conferidos")

    def run_static_validation(self, workspace):
        validate_templates()
        reconcile_token = validate_compose(workspace)
        if reconcile_token == self.reconcile_token:
            raise RuntimeError("Token sintetico de conciliacao repetido entre etapas.")
        validate_caddy(workspace, self.caddy_ref)

    def run_stage_before(self):
        state = self.fixture_state()
        if state["mode"] != "legacy":
            raise RuntimeError("Fixture deveria iniciar no modo legado simulado.")
        expect_https(
            self.port, PUBLIC_HOST_TEST, "GET", "/", 200, self.certificate,
            body_contains=["site_institucional_sintetico"],
            label="antes: site publico preservado",
        )
        for method, path in (("GET", "/api/operator/session"), ("GET", "/painel")):
            expect_https(
                self.port, PUBLIC_HOST_TEST, method, path, 404, self.certificate,
                body_contains=["site_sem_api"],
                label=f"antes: site publico fecha {path}",
            )
        self.assert_review_routes(label="antes")
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel", 200, self.certificate,
            body_contains=["legacy_panel_served"],
            label="antes: /painel antigo servia o painel legado",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel?origem=legado", 200, self.certificate,
            body_contains=["legacy_panel_served"],
            label="antes: /painel antigo aceitava consulta",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/api/operator/conversations", 200, self.certificate,
            headers={"Authorization": f"Bearer {self.legacy_token}"},
            body_contains=['"legacy":true'],
            label="antes: token comum lia a fila no cenario legado simulado",
        )
        expect_https(
            self.port, APP_HOST_TEST, "POST", "/api/operator/conversations/poc%3Alegado-sem-dono/messages",
            200, self.certificate,
            headers={"Authorization": f"Bearer {self.legacy_token}",
                     "Content-Type": "application/json"},
            body=b'{"text":"legado"}',
            body_contains=['"legacy":true'],
            label="antes: escrita legada com token comum era aceita no cenario simulado",
        )
        state = self.fixture_state()
        if state["legacyWrites"] != 1:
            raise RuntimeError("Cenario anterior deveria ter registrado uma escrita legada.")
        if state["sendCalls"] != 0:
            raise RuntimeError("Ensaio antes da troca nao deveria chamar o novo envio.")
        CHECKS.ok("antes: estado inicial registrado sem dois escritores")

    def assert_review_routes(self, label):
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel/revisao?briefingId=sintetico", 200,
            self.certificate,
            body_contains=["panel_reached"], required_headers=receiver_headers(),
            label=f"{label}: revisao da arquiteta preservada",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel/revisao/briefing-1/arquivos", 200,
            self.certificate, body_contains=["panel_reached"],
            label=f"{label}: links profundos da revisao preservados",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/assets/app.js", 200, self.certificate,
            body_contains=["panel_reached"],
            label=f"{label}: recursos estaticos preservados",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/api/briefing/architect/queue", 200,
            self.certificate,
            headers={"Authorization": f"Bearer {self.architect_token}"},
            body_contains=["architect_reached"],
            label=f"{label}: credencial da arquiteta preservada",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/api/briefing/architect/queue", 401,
            self.certificate,
            headers={"Authorization": "Bearer credencial-sintetica-invalida"},
            body_contains=['{"error":"architect_unauthorized"}'],
            label=f"{label}: credencial invalida recusada na revisao",
        )
        expect_https(
            self.port, APP_HOST_TEST, "POST", "/api/briefing/architect/briefing-1/delivery",
            200, self.certificate,
            headers={"Authorization": f"Bearer {self.architect_token}",
                     "Content-Type": "application/json"},
            body=b"{}", body_contains=["architect_reached"],
            label=f"{label}: entrega de arquivos da revisao preservada",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/api/webhook", 200, self.certificate,
            body_contains=["webhook-meta"],
            label=f"{label}: receptor Meta preservado",
        )
        expect_https(
            self.port, APP_HOST_TEST, "POST", "/api/payments/asaas/webhook", 200,
            self.certificate, body_contains=["webhook-asaas"],
            label=f"{label}: receptor Asaas preservado",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/pagamento/dados-fiscais/sintetico", 200,
            self.certificate, body_contains=["client-page"],
            label=f"{label}: pagina da cliente preservada",
        )

    def run_stage_cutover(self, workspace, receiver_text):
        self.set_mode(workspace, "cutover")
        self.switch_receiver(workspace, receiver_text)
        self.reload_edge(workspace, edge_wrapper(True))
        self.restart_api()
        self.wait_gateway()
        wait_for_http(self.port, PANEL_HOST_TEST, "/login", self.certificate)

        # Entrada legada /painel no host novo redireciona ao login do operator-ui.
        for method, path, expected_location in (
            ("GET", "/painel", f"https://{PANEL_HOST_TEST}/login?"),
            ("HEAD", "/painel", f"https://{PANEL_HOST_TEST}/login?"),
            ("GET", "/painel/", f"https://{PANEL_HOST_TEST}/login?"),
            ("GET", "/painel?origem=legado", f"https://{PANEL_HOST_TEST}/login?origem=legado"),
        ):
            expect_https(
                self.port, PANEL_HOST_TEST, method, path, 302, self.certificate,
                headers={"Cookie": "sintetico=1", "Authorization": "Bearer sintetico"},
                required_headers={**panel_headers(), "strict-transport-security": "max-age="},
                location=expected_location, forbid_set_cookie=True,
                forbid_fixture_hits={"api", "panel", "site", "operator-ui"},
                label=f"depois: {method} painel{path} -> 302 Location {expected_location}",
            )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/login", 200, self.certificate,
            body_contains=["operator_ui_page uri=/login"],
            required_headers={**panel_headers(), "x-operator-ui-hit": "operator-ui",
                              "strict-transport-security": "max-age="},
            forbid_fixture_hits={"api", "panel", "site"},
            label="depois: GET painel/login -> 200 no operator-ui separado",
        )
        for method, path in (
            ("GET", "/api/operator/session"),
            ("POST", "/api/operator/session"),
            ("GET", "/api/operator/conversations"),
        ):
            expect_https(
                self.port, PANEL_HOST_TEST, method, path, 404, self.certificate,
                headers={"Cookie": "__Host-urbana-operator=sintetico",
                         "Origin": f"https://{PANEL_HOST_TEST}",
                         "Content-Type": "application/json"},
                body=LOGIN_BODY.encode("utf-8") if method == "POST" else None,
                body_contains=['"error":"not_found"'],
                forbid_fixture_hits={"api", "panel", "site", "operator-ui"},
                label=f"depois: {method} painel{path} -> 404 direto bloqueado no gateway",
            )

        # Painel legado preservado no host novo: revisao, links, assets e API da arquiteta.
        for path, marker in (
            ("/painel/revisao?briefingId=sintetico", "panel_reached"),
            ("/painel/revisao/abc/deep-link", "panel_reached"),
            ("/assets/app.js", "panel_reached"),
        ):
            expect_https(
                self.port, PANEL_HOST_TEST, "GET", path, 200, self.certificate,
                headers={"Cookie": "sintetico=1", "Authorization": "Bearer sintetico",
                         "Origin": "https://origem-estrangeira.urbana.test"},
                body_contains=[marker], body_absent=["cookie_leak", "auth_leak"],
                label=f"depois: painel{path} -> revisao preservada sem cookie/auth",
            )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/briefing/architect/queue", 200,
            self.certificate,
            headers={"Authorization": f"Bearer {self.architect_token}",
                     "Cookie": "__Host-urbana-operator=sintetico", "Origin": "https://origem-estrangeira.urbana.test"},
            body_contains=["architect_reached"],
            label="depois: API da arquiteta preservada no host novo",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/briefing/architect/queue", 401,
            self.certificate, headers={"Authorization": "Bearer credencial-sintetica-invalida"},
            body_contains=['{"error":"architect_unauthorized"}'],
            label="depois: credencial invalida recusada no host novo",
        )
        self.assert_review_routes(label="depois")

        # Receptor existente: /painel antigo redireciona somente a entrada exata.
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel", 302, self.certificate,
            required_headers={"cache-control": "private, no-store"},
            location=f"https://{PANEL_HOST_TEST}/painel",
            label="depois: GET /painel antigo redireciona ao host novo",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel/", 302, self.certificate,
            location=f"https://{PANEL_HOST_TEST}/painel/",
            label="depois: GET /painel/ antigo redireciona ao host novo",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel?origem=legado", 302, self.certificate,
            location=f"https://{PANEL_HOST_TEST}/painel?origem=legado",
            label="depois: redirecionamento preserva consulta",
        )
        for method, path in (
            ("GET", "/painel/outro"),
            ("GET", "/painel-desconhecido"),
            ("POST", "/painel"),
            ("GET", "/api/operator/session"),
            ("POST", "/api/operator/session"),
            ("GET", "/api/operator/conversations"),
            ("POST", "/api/operator/conversations/poc%3Alegado-sem-dono/messages"),
            ("GET", "/api/v1/health"),
            ("GET", "/fora-da-lista"),
        ):
            expect_https(
                self.port, APP_HOST_TEST, method, path, 404, self.certificate,
                headers={"Origin": f"https://{PANEL_HOST_TEST}",
                         "Content-Type": "application/json"},
                body=LOGIN_BODY.encode("utf-8") if method == "POST" else None,
                body_absent=["panel_reached", "legacy_panel_served"],
                label=f"depois: {method} app-hml{path} permanece 404 (sem redirecionar outras rotas)",
            )

        # Escritas legadas suspensas, token comum recusado e simulacao desligada.
        before = self.fixture_state()
        if before["legacyWrites"] != 1:
            raise RuntimeError("Escrita legada deveria permanecer suspensa.")
        expect_https(
            self.port, APP_HOST_TEST, "POST", "/api/panel/conversations/poc%3Alegado-sem-dono/messages",
            404, self.certificate,
            headers={"Authorization": f"Bearer {self.legacy_token}",
                     "Content-Type": "application/json"},
            body=b'{"text":"tentativa-legada"}',
            label="depois: escrita legada via app-hml bloqueada",
        )
        for method, path in (
            ("GET", "/api/panel/conversations"),
            ("POST", "/api/panel/conversations/poc%3Alegado-sem-dono/messages"),
            ("GET", "/api/panel/accounts"),
        ):
            expect_https(
                self.port, PANEL_HOST_TEST, method, path, 401, self.certificate,
                headers={"Authorization": f"Bearer {self.legacy_token}",
                         "Content-Type": "application/json"},
                body=b'{"text":"token-comum"}' if method == "POST" else None,
                body_contains=['"session_required"'],
                label=f"depois: {method} {path} com token comum recusado",
            )
        status, body = self.api_internal(
            "GET", "/api/operator/conversations",
            headers={"Authorization": f"Bearer {self.legacy_token}"},
        )
        if status != 401 or "session_required" not in body:
            raise RuntimeError("Token comum deveria ser recusado tambem na API interna.")
        CHECKS.ok("depois: token comum recusado tambem na API interna")
        status, body = self.api_internal(
            "GET", "/api/poc/conversations/sintetico",
            headers={"Authorization": f"Bearer {self.poc_token}"},
        )
        if status != 404:
            raise RuntimeError("Simulacao Hermes deveria estar desligada na API interna.")
        CHECKS.ok("depois: simulacao Hermes desligada na API interna")
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/poc/conversations/sintetico", 404,
            self.certificate, headers={"Authorization": f"Bearer {self.poc_token}"},
            label="depois: rota de simulacao ausente no gateway",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", RECONCILE_PATH, 404, self.certificate,
            headers={"Authorization": f"Bearer {self.reconcile_token}"},
            label="depois: reconciliacao nao exposta pelo gateway",
        )
        status, _ = self.api_internal(
            "POST", RECONCILE_PATH,
            headers={"Authorization": f"Bearer {self.reconcile_token}"},
        )
        if status != 404:
            raise RuntimeError("Reconciliacao deveria permanecer default-off fora da janela.")
        CHECKS.ok("depois: reconciliacao default-off na API interna")
        after = self.fixture_state()
        if after["legacyWrites"] != 1 or after["sendCalls"] != 0:
            raise RuntimeError("Tentativas bloqueadas nao podem alterar contadores de escrita.")

        # Sessao individual nova: CEO e atendente.
        self.login(LOGIN_BODY, None, label="depois: login sem Origin recusado")
        self.login(LOGIN_BODY, "https://outro.urbana.test",
                   label="depois: login com Origin estrangeiro recusado")
        self.login(LOGIN_BODY, f"http://{PANEL_HOST_TEST}",
                   label="depois: login com Origin HTTP recusado")
        ceo_cookie, _, _ = self.login(LOGIN_BODY, f"https://{PANEL_HOST_TEST}",
                                      label="depois: login CEO no host novo com cookie __Host-")
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/session", 200, self.certificate,
            headers={"Cookie": ceo_cookie},
            body_contains=['"role":"CEO"'],
            required_headers={"cache-control": "no-store"},
            label="depois: sessao CEO consultada",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/session", 401, self.certificate,
            body_contains=['"session_required"'],
            label="depois: sessao ausente recusada",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/session", 401, self.certificate,
            headers={"Cookie": "__Host-urbana-operator=valor-sintetico-invalido"},
            body_contains=['"session_required"'],
            label="depois: cookie invalido recusado",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/conversations", 200,
            self.certificate, headers={"Cookie": ceo_cookie},
            body_contains=['"status":"ASSUMED"', '"responsible":null'],
            label="depois: registro legado sem autor aparece ASSUMED sem responsavel",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST",
            "/api/panel/conversations/poc%3Alegado-sem-dono/assume", 409, self.certificate,
            headers={"Cookie": ceo_cookie, "Origin": f"https://{PANEL_HOST_TEST}"},
            body_contains=['"ALREADY_ASSUMED"'],
            label="depois: registro legado sem autor bloqueia tomada antes da conciliacao",
        )
        attendant_cookie, _, _ = self.login(
            ATTENDANT_LOGIN_BODY, f"https://{PANEL_HOST_TEST}",
            label="depois: login atendente no host novo",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/session", 200, self.certificate,
            headers={"Cookie": attendant_cookie},
            body_contains=['"role":"ATTENDANT"'],
            label="depois: sessao atendente consultada",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/accounts", 403, self.certificate,
            headers={"Cookie": attendant_cookie},
            body_contains=['"forbidden"'],
            label="depois: atendente nao administra contas",
        )
        throwaway_cookie, _, _ = self.login(
            ATTENDANT_LOGIN_BODY, f"https://{PANEL_HOST_TEST}",
            label="depois: segundo login sintetico para testar saida",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "DELETE", "/api/panel/session", 403, self.certificate,
            headers={"Origin": "https://outro.urbana.test", "Cookie": throwaway_cookie},
            body_contains=['"origin_not_allowed"'],
            label="depois: saida com Origin estrangeiro recusada",
        )
        status, _, set_cookies, _ = expect_https(
            self.port, PANEL_HOST_TEST, "DELETE", "/api/panel/session", 204, self.certificate,
            headers={"Origin": f"https://{PANEL_HOST_TEST}", "Cookie": throwaway_cookie},
            label="depois: saida com Origin e cookie encerra sessao",
        )
        removals = [value for value in set_cookies if value.startswith("__Host-urbana-operator=")]
        if not removals or "Max-Age=0" not in removals[0] or "Path=/" not in removals[0] \
                or "Secure" not in removals[0] or "HttpOnly" not in removals[0] \
                or "SameSite=Strict" not in removals[0] or "Domain=" in removals[0]:
            raise RuntimeError("Saida deveria apagar o cookie __Host- com atributos seguros.")
        CHECKS.ok("depois: saida apaga cookie __Host- com Max-Age=0 e atributos seguros")
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/session", 401, self.certificate,
            headers={"Cookie": throwaway_cookie},
            body_contains=['"session_required"'],
            label="depois: cookie encerrado recusado",
        )

        # Janela autorizada de conciliacao administrativa (overlay + token proprio).
        self.set_mode(workspace, "reconcile")
        self.restart_api()
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", RECONCILE_PATH, 404, self.certificate,
            headers={"Authorization": f"Bearer {self.reconcile_token}"},
            label="janela: endpoint administrativo nunca exposto pelo gateway",
        )
        for label, headers in (
            ("sem token", {}),
            ("token errado", {"Authorization": "Bearer valor-sintetico-errado"}),
            ("token comum legado", {"Authorization": f"Bearer {self.legacy_token}"}),
            ("cookie do painel sem bearer", {"Cookie": ceo_cookie, "Authorization": f"Bearer {ceo_cookie}"}),
        ):
            status, body = self.api_internal("POST", RECONCILE_PATH, headers=headers)
            if status != 401 or "admin_required" not in body:
                raise RuntimeError(f"Conciliacao deveria recusar {label} com 401 admin_required.")
        CHECKS.ok("janela: conciliacao exige token bearer proprio e recusa token comum/cookie")
        status, body = self.api_internal(
            "POST", RECONCILE_PATH,
            headers={"Authorization": f"Bearer {self.reconcile_token}"},
        )
        if status != 200:
            raise RuntimeError(f"Conciliacao retornou HTTP {status}.")
        receipt = json.loads(body)
        if receipt != {"examined": 1, "released": 1, "skipped": 0}:
            raise RuntimeError("Primeiro recibo de conciliacao divergente.")
        CHECKS.ok("janela: conciliacao liberou a fila legada sem responsavel (1/1/0)")
        state = self.fixture_state()
        if state["conversation"]["mode"] != "HUMAN" or state["conversation"]["version"] != 5 \
                or state["conversation"]["attendancePresent"] is not False \
                or state["conversation"]["messageCount"] != 1:
            raise RuntimeError("Conciliacao alterou modo, versao, atendimento ou historico.")
        released_audits = [line for line in state["audits"]
                           if "action=reconcile " in line and "result=released" in line]
        if len(released_audits) != 1 or "operatorId=legacy-reconciliation" not in released_audits[0] \
                or "conversationRef=conv-legado-1" not in released_audits[0]:
            raise RuntimeError("Auditoria da conciliacao ausente ou divergente.")
        for secret_like in (HISTORY_TEXT, "ceo@urbana.test", self.reconcile_token,
                            self.legacy_token, ceo_cookie):
            if any(secret_like in line for line in state["audits"]):
                raise RuntimeError("Auditoria copiou conteudo, e-mail ou credencial.")
        CHECKS.ok("janela: auditoria registra ator interno, conversa e resultado sem conteudo/segredos")
        status, body = self.api_internal(
            "POST", RECONCILE_PATH,
            headers={"Authorization": f"Bearer {self.reconcile_token}"},
        )
        if status != 200 or json.loads(body) != {"examined": 0, "released": 0, "skipped": 0}:
            raise RuntimeError("Repeticao da conciliacao nao foi idempotente.")
        state = self.fixture_state()
        released_audits = [line for line in state["audits"]
                           if "action=reconcile " in line and "result=released" in line]
        if len(released_audits) != 1:
            raise RuntimeError("Conciliacao repetida duplicou auditoria de liberacao.")
        CHECKS.ok("janela: conciliacao repetida e idempotente (0/0/0, sem auditoria duplicada)")

        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/conversations", 200,
            self.certificate, headers={"Cookie": ceo_cookie},
            body_contains=['"waitingCount":1', '"status":"WAITING"', '"responsible":null'],
            label="janela: fila mostra conversa WAITING sem responsavel",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/conversations/poc%3Alegado-sem-dono",
            200, self.certificate, headers={"Cookie": ceo_cookie},
            body_contains=[HISTORY_TEXT, '"mode":"HUMAN"', '"version":5'],
            label="janela: historico e modo humano preservados apos conciliacao",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", "/api/panel/conversations/poc%3Alegado-sem-dono/assume",
            200, self.certificate,
            headers={"Cookie": attendant_cookie, "Origin": f"https://{PANEL_HOST_TEST}"},
            body_contains=['"status":"ASSUMED"', '"duplicate":false'],
            label="janela: atendente assume conversa reconciliada",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", "/api/panel/conversations/poc%3Alegado-sem-dono/assume",
            200, self.certificate,
            headers={"Cookie": attendant_cookie, "Origin": f"https://{PANEL_HOST_TEST}"},
            body_contains=['"duplicate":true'],
            label="janela: repetir tomada pela mesma pessoa e idempotente",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", "/api/panel/conversations/poc%3Alegado-sem-dono/assume",
            409, self.certificate,
            headers={"Cookie": ceo_cookie, "Origin": f"https://{PANEL_HOST_TEST}"},
            body_contains=['"ALREADY_ASSUMED"'],
            label="janela: CEO respeita a posse da atendente",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", "/api/panel/conversations/poc%3Alegado-sem-dono/messages",
            400, self.certificate,
            headers={"Cookie": attendant_cookie, "Origin": f"https://{PANEL_HOST_TEST}",
                     "Content-Type": "application/json"},
            body=b'{"text":"resposta-sintetica-do-ensaio"}',
            body_contains=['"invalid_idempotency_key"'],
            label="janela: envio exige Idempotency-Key",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", "/api/panel/conversations/poc%3Alegado-sem-dono/messages",
            403, self.certificate,
            headers={"Cookie": attendant_cookie, "Origin": "https://outro.urbana.test",
                     "Idempotency-Key": "idem-ensaio-1", "Content-Type": "application/json"},
            body=b'{"text":"resposta-sintetica-do-ensaio"}',
            body_contains=['"origin_not_allowed"'],
            label="janela: envio exige Origin do painel",
        )
        send_headers = {
            "Cookie": attendant_cookie, "Origin": f"https://{PANEL_HOST_TEST}",
            "Idempotency-Key": "idem-ensaio-1", "Content-Type": "application/json",
            "X-Operator-Id": "conta-ceo",
        }
        status, _, _, send_body = expect_https(
            self.port, PANEL_HOST_TEST, "POST",
            "/api/panel/conversations/poc%3Alegado-sem-dono/messages", 200,
            self.certificate, headers=send_headers,
            body=b'{"text":"resposta-sintetica-do-ensaio"}',
            body_contains=['"status":"SENT"', '"duplicate":false', MESSAGE_TEXT],
            label="janela: atendente envia resposta unica pela sessao individual",
        )
        first_event = json.loads(send_body)["eventId"]
        state = self.fixture_state()
        if state["sendCalls"] != 1 or state["conversation"]["messageCount"] != 2:
            raise RuntimeError("Envio unico deveria gerar uma chamada e uma mensagem nova.")
        if state["conversation"]["messageCount"] != 2 or state["legacyWrites"] != 1:
            raise RuntimeError("Contadores divergiram apos envio novo.")
        if state["conversation"]["messages"][-1]["author"] != "conta-atendente":
            raise RuntimeError("Autoria deveria vir da sessao, ignorando cabecalho forjado.")
        CHECKS.ok("janela: autoria vem da sessao e ignora X-Operator-Id forjado")
        status, _, _, duplicate_body = expect_https(
            self.port, PANEL_HOST_TEST, "POST",
            "/api/panel/conversations/poc%3Alegado-sem-dono/messages", 200,
            self.certificate, headers=send_headers,
            body=b'{"text":"resposta-sintetica-do-ensaio"}',
            body_contains=['"duplicate":true', MESSAGE_TEXT],
            label="janela: repeticao identica nao reenvia",
        )
        if json.loads(duplicate_body)["eventId"] != first_event:
            raise RuntimeError("Repeticao idempotente devolveu evento diferente.")
        state = self.fixture_state()
        if state["sendCalls"] != 1 or state["conversation"]["messageCount"] != 2:
            raise RuntimeError("Repeticao idempotente reenviou ou duplicou historico.")
        expect_https(
            self.port, PANEL_HOST_TEST, "POST",
            "/api/panel/conversations/poc%3Alegado-sem-dono/messages", 409,
            self.certificate, headers=send_headers,
            body=b'{"text":"conteudo-divergente"}',
            body_contains=['"IDEMPOTENCY_CONFLICT"'],
            label="janela: mesma chave com conteudo divergente gera conflito",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "POST", "/api/panel/accounts", 201, self.certificate,
            headers={"Cookie": ceo_cookie, "Origin": f"https://{PANEL_HOST_TEST}",
                     "Content-Type": "application/json"},
            body=json.dumps({"name": "Atendente Reforco", "email": CREATED_ACCOUNT_EMAIL,
                             "role": "ATTENDANT"}).encode("utf-8"),
            body_contains=[CREATED_ACCOUNT_EMAIL, '"role":"ATTENDANT"'],
            label="janela: CEO cria atendente adicional pela sessao",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/accounts", 200, self.certificate,
            headers={"Cookie": ceo_cookie},
            body_contains=[CREATED_ACCOUNT_EMAIL, "ceo@urbana.test"],
            label="janela: lista de contas contem CEO, atendente e conta nova",
        )
        state = self.fixture_state()
        if state["accountsCount"] != 3:
            raise RuntimeError("Conta nova nao foi persistida.")
        self.checkpoint = {
            "accountsCount": state["accountsCount"],
            "messageCount": state["conversation"]["messageCount"],
            "sendCalls": state["sendCalls"],
            "legacyWrites": state["legacyWrites"],
            "auditCount": state["auditCount"],
        }
        self.ceo_cookie = ceo_cookie
        self.attendant_cookie = attendant_cookie

    def run_stage_rollback(self, workspace, previous_receiver):
        self.assert_safety_gate("redirect", "troca: criterios de interrupcao")
        # Injeta um destino errado para comprovar que o criterio detecta e interrompe.
        self.reload_edge(workspace, broken_edge_wrapper())
        self.assert_safety_gate("redirect", "falha simulada de destino", expect_failure=True)
        # Restaura a versao/rotas anteriores (sem o redirecionamento novo),
        # mantendo a API na configuracao segura e os dados persistidos.
        self.reload_edge(workspace, edge_wrapper(True))
        self.set_mode(workspace, "cutover")
        self.switch_receiver(workspace, previous_receiver)
        self.restart_api()
        state = self.fixture_state()
        if state["mode"] != "cutover":
            raise RuntimeError("Rollback deveria manter conciliacao default-off.")
        status, _ = self.api_internal(
            "POST", RECONCILE_PATH,
            headers={"Authorization": f"Bearer {self.reconcile_token}"},
        )
        if status != 404:
            raise RuntimeError("Reconciliacao deveria voltar a default-off apos rollback.")
        CHECKS.ok("reversao: reconciliacao voltou a default-off")
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel", 404, self.certificate,
            body_absent=["legacy_panel_served", "panel_reached"],
            label="reversao: /painel antigo volta a ficar bloqueado sem redirecionamento",
        )
        expect_https(
            self.port, APP_HOST_TEST, "GET", "/painel/", 404, self.certificate,
            label="reversao: /painel/ antigo volta a ficar bloqueado",
        )
        self.assert_review_routes(label="reversao")
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/painel", 302, self.certificate,
            required_headers={**panel_headers(),
                              "strict-transport-security": "max-age="},
            location=f"https://{PANEL_HOST_TEST}/login?",
            forbid_fixture_hits={"api", "panel", "site", "operator-ui"},
            label="reversao: /painel no host novo continua redirecionando ao login",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/login", 200, self.certificate,
            required_headers={**panel_headers(), "x-operator-ui-hit": "operator-ui"},
            body_contains=["operator_ui_page uri=/login"],
            forbid_fixture_hits={"api", "panel", "site"},
            label="reversao: login 200 no operator-ui separado continua disponivel",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/session", 200, self.certificate,
            headers={"Cookie": self.ceo_cookie},
            body_contains=['"role":"CEO"'],
            label="reversao: sessao nova preservada apos reinicio da API",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/accounts", 200, self.certificate,
            headers={"Cookie": self.ceo_cookie},
            body_contains=[CREATED_ACCOUNT_EMAIL],
            label="reversao: conta nova preservada sem perda",
        )
        expect_https(
            self.port, PANEL_HOST_TEST, "GET", "/api/panel/conversations/poc%3Alegado-sem-dono",
            200, self.certificate, headers={"Cookie": self.ceo_cookie},
            body_contains=[HISTORY_TEXT, MESSAGE_TEXT, '"mode":"HUMAN"', '"version":5'],
            label="reversao: historico, mensagem nova e modo humano preservados",
        )
        after = self.fixture_state()
        if after["sendCalls"] != self.checkpoint["sendCalls"] \
                or after["conversation"]["messageCount"] != self.checkpoint["messageCount"] \
                or after["accountsCount"] != self.checkpoint["accountsCount"] \
                or after["legacyWrites"] != self.checkpoint["legacyWrites"]:
            raise RuntimeError("Reversao perdeu dados ou reenviou mensagem.")
        CHECKS.ok("reversao: contadores preservados sem reenvio")
        expect_https(
            self.port, PANEL_HOST_TEST, "POST",
            "/api/panel/conversations/poc%3Alegado-sem-dono/messages", 200,
            self.certificate,
            headers={"Cookie": self.attendant_cookie,
                     "Origin": f"https://{PANEL_HOST_TEST}",
                     "Idempotency-Key": "idem-ensaio-1",
                     "Content-Type": "application/json"},
            body=b'{"text":"resposta-sintetica-do-ensaio"}',
            body_contains=['"duplicate":true', MESSAGE_TEXT],
            label="reversao: repetir chave concluida devolve recibo sem reenvio",
        )
        final = self.fixture_state()
        if final["sendCalls"] != self.checkpoint["sendCalls"] \
                or final["conversation"]["messageCount"] != self.checkpoint["messageCount"]:
            raise RuntimeError("Repeticao apos reversao reenviou mensagem.")
        self.assert_safety_gate("blocked", "reversao: criterios de interrupcao")
        self.previous_receiver_hash = hashlib.sha256(previous_receiver.encode()).hexdigest()

    def cleanup(self):
        if not self.created:
            for network in reversed(self.networks):
                docker("network", "rm", network, check=False)
            return
        for service in ("edge", "gateway", "receiver", "api", "panel", "legacy-panel", "operator-ui", "site"):
            name = self.names.get(service)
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

    def write_report(self, path, result, checks, error=None):
        report = {
            "task": "I04 #26 ensaio local de troca do operador e reversao",
            "result": result,
            "startedAt": self.started_at,
            "finishedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "durationSeconds": round(monotonic() - self.started_monotonic, 2) if hasattr(self, "started_monotonic") else None,
            "checksPassed": checks,
            "versions": self.versions,
            "hashesSha256": {
                str(path.relative_to(REPO)): sha256_file(path)
                for path in (
                    RECEIVER_CADDYFILE, GATEWAY_CADDYFILE, ASAAS_COMPOSE,
                    RECONCILE_COMPOSE, CUTOVER_ENV_TEMPLATE, PANEL_EDGE_CADDYFILE,
                    FIXTURE_JAVA,
                )
            },
            "fixtureStateSummary": getattr(self, "checkpoint", None),
            "localOnly": True,
            "operationalPrerequisites": [
                "DNS e certificado publico do host do painel",
                "VPS compartilhada e proxy persistente com janela autorizada",
                "Imagens da API/painel/gateway publicadas por digest",
                "Bootstrap real da CEO em arquivo privado fora do Git",
                "Aceite comercial/juridico da I05",
            ],
        }
        if error is not None:
            report["errorType"] = type(error).__name__
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        path.chmod(0o600)

    def run(self):
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.started_monotonic = monotonic()
        self.check_local_docker()
        report_path = Path(self.options.report) if self.options.report else None
        error = None
        try:
            with TemporaryDirectory(prefix="urbana-operator-cutover-") as temporary:
                self.workspace = Path(temporary)
                self.workspace.chmod(0o755)
                self.run_static_validation(self.workspace)
                self.start_services(self.workspace)
                self.wait_fixture()
                actual_receiver = RECEIVER_CADDYFILE.read_text(encoding="utf-8")
                previous_receiver = previous_receiver_text(actual_receiver)
                self.run_stage_before()
                self.run_stage_cutover(self.workspace, actual_receiver)
                self.run_stage_rollback(self.workspace, previous_receiver)
                self.cleanup()
        except Exception as failure:
            error = failure
            try:
                self.cleanup()
            except Exception:
                pass
            if report_path:
                self.write_report(report_path, "FAIL", CHECKS.count, failure)
            raise
        if report_path:
            self.write_report(report_path, "PASS", CHECKS.count)
        print(f"PASS {CHECKS.count} verificacoes concluidas", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--local-caddy-image", required=True,
        help="Imagem oficial do Caddy ja presente no cache local do Docker",
    )
    parser.add_argument(
        "--local-java-image", default="eclipse-temurin:21-jdk-jammy",
        help="Imagem JDK 21 local usada somente pela fixture HTTP simulada",
    )
    parser.add_argument("--report", help="Caminho fora do repositorio para o resumo JSON sem segredos")
    options = parser.parse_args()
    Rehearsal(options).run()


if __name__ == "__main__":
    main()
