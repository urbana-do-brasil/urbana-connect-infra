#!/usr/bin/env python3
"""Rehearse a web edge rollback using local fixture upstreams only."""

import argparse
import http.client
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def edge_configuration(upstream):
    return f"""{{
	auto_https off
}}

http://site.urbana.test:8080 {{
	reverse_proxy {upstream}:8080
}}

http://apex.urbana.test:8080 {{
	redir http://site.urbana.test{{uri}} 308
}}

http://panel.urbana.test:8080 {{
	reverse_proxy panel:8080
}}

http://legacy.urbana.test:8080 {{
	reverse_proxy receiver:8080
}}
"""


def request(port, host, path, method="GET"):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        client.request(method, path, headers={"Host": f"{host}.urbana.test"})
        response = client.getresponse()
        return response.status, response.read().decode().strip(), response.getheader("Location")
    finally:
        client.close()


def expect(port, host, path, status, body=None, *, method="GET", location=None):
    actual_status, actual_body, actual_location = request(port, host, path, method)
    if status != actual_status or (body is not None and body != actual_body):
        raise RuntimeError(f"{method} {host}{path}: {actual_status} {actual_body!r}")
    if location is not None and location != actual_location:
        raise RuntimeError(f"{host}{path}: expected {location}, got {actual_location}")
    print(f"PASS {method} {host}{path} -> {status}", flush=True)


def wait_for_fixture(port):
    deadline = monotonic() + 15
    while monotonic() < deadline:
        try:
            if request(port, "site", "/")[0] == 200 and request(port, "legacy", "/painel/revisao")[0] == 200:
                return
        except OSError:
            pass
        sleep(0.25)
    raise RuntimeError("Local fixtures did not start")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-caddy-image", required=True, help="Caddy image already present in the local Docker cache")
    options = parser.parse_args()
    context = docker("context", "show")
    endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith("unix://") or os.environ.get("DOCKER_HOST"):
        raise SystemExit("Use a local Unix socket Docker context with DOCKER_HOST unset")

    image = docker("image", "inspect", "--format", "{{.Id}}", options.local_caddy_image)

    project = f"urbana-site-recovery-{uuid4().hex[:10]}"
    front, back = f"{project}-front", f"{project}-back"
    networks, containers = [], []
    print(f"Local Caddy image {image}", flush=True)
    fixtures = {
        "legacy-site": ':8080 {\n respond "site legado simulado"\n}\n',
        "candidate": ':8080 {\n respond "nova versão simulada"\n}\n',
        "panel": ':8080 {\n respond "rota de painel preservada"\n}\n',
        "api": ':8081 {\n respond "receptor preservado"\n}\n',
    }
    receiver = Path(__file__).resolve().parents[1] / "asaas" / "Caddyfile.asaas"

    def add_service(name, network, config, *extra):
        container = f"{project}-{name}"
        docker("create", "--pull", "never", "--name", container, "--network", network,
               "--network-alias", name, "--mount", f"type=bind,src={config},dst=/etc/caddy/Caddyfile,readonly",
               *extra, image)
        containers.append(container)
        docker("start", container)
        return container

    with TemporaryDirectory(prefix=f"{project}-") as workspace:
        folder = Path(workspace)
        folder.chmod(0o755)
        for name, content in fixtures.items():
            (folder / name).write_text(content, encoding="utf-8")
        active = folder / "edge"
        backup = edge_configuration("legacy-site")
        active.write_text(backup, encoding="utf-8")
        try:
            docker("network", "create", front)
            networks.append(front)
            docker("network", "create", "--internal", back)
            networks.append(back)
            for name in fixtures:
                add_service(name, front if name in {"legacy-site", "candidate"} else back, folder / name)
            add_service("receiver", back, receiver)
            edge = add_service("edge", front, active, "-p", "127.0.0.1::8080")
            docker("network", "connect", back, edge)
            port = int(docker("port", edge, "8080/tcp").rsplit(":", 1)[1])
            bindings = json.loads(docker("inspect", edge))[0]["NetworkSettings"]["Ports"]["8080/tcp"]
            if len(bindings) != 1 or bindings[0]["HostIp"] != "127.0.0.1":
                raise RuntimeError("The fixture edge must only be exposed to loopback")
            if docker("network", "inspect", back, "--format", "{{.Internal}}") != "true":
                raise RuntimeError("The backend fixture does not have an isolated network")
            if docker("inspect", f"{project}-candidate", "--format", "{{len .NetworkSettings.Networks}}") != "1":
                raise RuntimeError("The site fixture should only be connected to its own network")
            wait_for_fixture(port)

            def reload_edge(config):
                active.write_text(config, encoding="utf-8")
                docker("exec", edge, "caddy", "validate", "--config", "/etc/caddy/Caddyfile")
                docker("exec", edge, "caddy", "reload", "--config", "/etc/caddy/Caddyfile")

            def check_legacy_routes():
                expect(port, "legacy", "/painel/revisao/sintetico", 200, "rota de painel preservada")
                expect(port, "legacy", "/assets/sintetico.css", 200, "rota de painel preservada")
                expect(port, "legacy", "/api/briefing/architect/sintetico", 200, "rota de painel preservada")
                expect(port, "legacy", "/api/webhook", 200, "receptor preservado")
                expect(port, "legacy", "/api/payments/asaas/webhook", 200, "receptor preservado", method="POST")
                expect(port, "legacy", "/fora-da-lista", 404)

            expect(port, "site", "/sobre-n%C3%B3s", 200, "site legado simulado")
            expect(port, "apex", "/home?origem=teste", 308, location="http://site.urbana.test/home?origem=teste")
            check_legacy_routes()

            reload_edge(edge_configuration("candidate"))
            expect(port, "site", "/", 200, "nova versão simulada")
            docker("stop", f"{project}-candidate")
            expect(port, "site", "/", 502)
            check_legacy_routes()

            reload_edge(backup)
            expect(port, "site", "/sobre-n%C3%B3s", 200, "site legado simulado")
            expect(port, "panel", "/painel/revisao", 200, "rota de painel preservada")
            check_legacy_routes()

            docker("start", f"{project}-candidate")
            reload_edge(edge_configuration("candidate"))
            wait_for_fixture(port)
            expect(port, "site", "/", 200, "nova versão simulada")
            reload_edge(backup)
            expect(port, "site", "/", 200, "site legado simulado")
        finally:
            for container in reversed(containers):
                docker("rm", "-f", "-v", container)
            for network in reversed(networks):
                docker("network", "rm", network)


if __name__ == "__main__":
    main()
