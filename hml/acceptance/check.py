import argparse
import hashlib
import http.client
import json
import secrets
import subprocess
import time
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from model_fixture import REPLY


PROJECT = "urbana-connect-hml"
SERVICES = {"api", "hermes", "model-proxy", "mongodb"}
JPEG = bytes.fromhex("ffd8ffe000104a4649460001")
MESSAGE = "Olá, sou um contato fictício do teste integrado."


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class Acceptance:
    def __init__(self, inventory, stack_dir, env_file, ansible):
        self.ansible = [ansible, "-i", str(inventory), str(Path(__file__).resolve().parents[1] / "operate.yml")]
        self.compose = ["docker", "compose", "-p", PROJECT, "--project-directory", str(stack_dir),
                        "--env-file", str(env_file), "-f", str(stack_dir / "compose.yaml"),
                        "-f", str(stack_dir / "compose.acceptance.yaml")]
        env = dict(line.split("=", 1) for line in env_file.read_text().splitlines() if line and not line.startswith("#"))
        self.origin = env["HML_ORIGIN"].rstrip("/")
        parsed_origin = urlsplit(self.origin)
        if parsed_origin.scheme != "http" or parsed_origin.hostname != "127.0.0.1":
            raise ValueError("Use um endereço HTTP no loopback para a prova local.")
        self.poc_auth = {"Authorization": f"Bearer {env['HERMES_POC_API_TOKEN']}"}
        self.browser = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        self.alias = "aceite-hml-" + secrets.token_hex(6)
        self.contact = "poc:" + self.alias
        self.conversation = "/api/poc/conversations/" + self.alias
        self.token = secrets.token_urlsafe(32)
        self.briefing = "/briefing/" + self.token + "/api"

    def action(self, name):
        result = subprocess.run(self.ansible + ["-e", "hml_action=" + name], check=True, text=True, capture_output=True)
        recap = result.stdout.split("PLAY RECAP", 1)[-1].strip("*\n ")
        print(f"Ansible {name}: {recap}", flush=True)

    def docker(self, *args, data=None):
        result = subprocess.run(self.compose + list(args), check=True, text=True, input=data, capture_output=True)
        return result.stdout.strip()

    def request(self, path, expected, *, body=None, headers=None, method=None):
        request = Request(self.origin + path, data=body, headers=headers or {}, method=method)
        try:
            with self.browser.open(request, timeout=20) as response:
                status, content = response.status, response.read()
        except HTTPError as error:
            status, content = error.code, error.read()
        if status != expected:
            raise RuntimeError(f"{request.get_method()} {path.replace(self.token, '[link-privado]')}: HTTP {status}, esperado {expected}")
        return content

    def json_request(self, path, expected=200, *, payload=None, headers=None, method=None):
        headers = dict(headers or {})
        if payload is not None:
            headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode() if payload is not None else None
        return json.loads(self.request(path, expected, body=data, headers=headers, method=method))

    def health(self):
        require(self.request("/api/v1/health", 200).strip() == b"OK", "Resposta de saúde inesperada.")
        require(self.request("/api/v1/readiness", 200).strip() == b"READY", "Resposta de prontidão inesperada.")
        running = set(self.docker("ps", "--status", "running", "--services").splitlines())
        require(running == SERVICES, f"Serviços em execução inesperados: {sorted(running)}.")

    def event(self, text):
        payload = {"eventId": self.alias + "-" + secrets.token_hex(6), "type": "TEXT",
                   "text": text, "occurredAt": datetime.now(timezone.utc).isoformat()}
        return self.json_request(self.conversation + "/messages", 202, payload=payload, headers=self.poc_auth)

    def projection(self):
        return self.json_request(self.conversation, headers=self.poc_auth)

    def wait_for_turn(self):
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            projection = self.projection()
            turn = projection.get("turn") or {}
            messages = [message.get("text") or "" for message in projection.get("messages", [])]
            if turn.get("status") == "COMPLETED" and MESSAGE in messages and any(
                    text.endswith(REPLY) for text in messages):
                return projection["conversation"]["id"]
            if turn.get("status") in {"FAILED", "FAILED_SAFE", "CANCELLED", "ABANDONED"}:
                break
            time.sleep(2)
        raise RuntimeError(f"O simulador não concluiu a mensagem fictícia. Último estado: {turn.get('status')}, falha: {turn.get('failureClass')}")

    def mongo(self, js):
        return self.docker("exec", "-T", "mongodb", "mongosh", "--quiet", "urbana-connect-hml", "--eval", js)

    def seed_briefing(self, conversation):
        row = {"_id": self.alias, "provider": "ASAAS", "conversationId": conversation,
               "contactId": self.contact, "contractingUnitId": self.alias, "serviceType": "DECOR_INTERIORES",
               "termsPresentationId": self.alias, "termsResource": "/fixture/termos",
               "billingType": "PIX", "status": "RELEASED", "current": True, "externalReference": self.alias,
               "idempotencyKey": self.alias, "briefingTokenHash": hashlib.sha256(self.token.encode()).hexdigest(),
               "requiresHumanReview": False, "providerStatus": "RECEIVED", "version": 0}
        js = ("const row = " + json.dumps(row) + "; "
              "row.expectedAmount = Decimal128('400.00'); "
              "row.createdAt = row.updatedAt = row.releasedAt = new Date(); "
              "if (!db.payment_charges.insertOne(row).acknowledged) quit(1);")
        self.mongo(js)

    def create_attachment(self):
        verification = self.json_request(self.briefing + "/verification", method="POST")
        require(verification["simulator"], "A verificação não foi emitida pelo simulador.")
        self.event(verification["code"])
        self.json_request(self.briefing + "/session")
        boundary = "urbana-fixture-" + secrets.token_hex(8)
        parts = (f'--{boundary}\r\nContent-Disposition: form-data; name="kind"\r\n\r\nPHOTO\r\n'
                 f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="ficticio.jpg"\r\n'
                 'Content-Type: image/jpeg\r\n\r\n').encode()
        content = parts + JPEG + f"\r\n--{boundary}--\r\n".encode()
        response = self.request(self.briefing + "/files", 201, body=content,
                                headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
        return json.loads(response)["id"]

    def hermes_snapshot(self):
        js = ("const row = db.reception_agent_session_links.findOne({_id:" + json.dumps(self.contact) + "});"
              "if (!row) quit(1); print(row.hermesSessionId);")
        session = self.mongo(js)
        code = ("import os,sys,urllib.request; "
                "q=urllib.request.Request('http://127.0.0.1:8642/api/sessions/'+sys.argv[1]+'/messages',"
                "headers={'Authorization':'Bearer '+os.environ['API_SERVER_KEY']}); "
                "print(urllib.request.urlopen(q,timeout=15).read().decode())")
        history = json.loads(self.docker("exec", "-T", "hermes", "python3", "-c", code, quote(session, safe="")))
        messages = history if isinstance(history, list) else history.get("messages", history.get("data", []))
        require(any(item.get("content") == REPLY for item in messages),
                "O histórico Hermes não contém a resposta fictícia.")
        return session, messages

    def volumes(self):
        result = subprocess.run(["docker", "volume", "inspect", *(PROJECT + "_" + suffix
                                  for suffix in ("mongo", "attachments", "hermes"))],
                                text=True, check=True, capture_output=True)
        return tuple((item["Name"], item["CreatedAt"], item["Mountpoint"]) for item in json.loads(result.stdout))

    def containers(self):
        result = {name: self.docker("ps", "--status", "running", "-q", name) for name in SERVICES}
        require(all(result.values()), "Faltam containers em execução.")
        return result

    def snapshot(self, attachment):
        projection = self.projection()
        briefing = self.json_request(self.briefing + "/session")
        require(any(item["id"] == attachment for item in briefing["attachments"]),
                "A sessão do briefing não lista o anexo original.")
        file = self.request(self.briefing + "/files/" + attachment, 200)
        require(file == JPEG, "O conteúdo baixado difere do anexo original.")
        return {"conversation": projection["conversation"]["id"], "messages": projection["messages"],
                "turn": projection["turn"], "briefing": briefing["briefingId"], "attachment": attachment,
                "sha256": hashlib.sha256(file).hexdigest(), "hermes": self.hermes_snapshot(),
                "volumes": self.volumes(), "containers": self.containers()}

    def run(self):
        self.action("apply")
        self.health()
        print("Primeira aplicação: saúde e prontidão HTTP 200, quatro serviços em execução.", flush=True)
        self.event(MESSAGE)
        conversation = self.wait_for_turn()
        self.seed_briefing(conversation)
        attachment = self.create_attachment()
        baseline = self.snapshot(attachment)
        print(f"Conversa e sessão criadas. Anexo autenticado, SHA-256 {baseline['sha256']}.", flush=True)
        self.action("apply")
        self.health()
        require(self.snapshot(attachment) == baseline, "O estado mudou na segunda aplicação.")
        print("Segunda aplicação: estado, containers e três volumes preservados.", flush=True)
        self.action("pause")
        require(not self.docker("ps", "--status", "running", "-q"), "Há containers em execução durante a pausa.")
        require(self.volumes() == baseline["volumes"], "Os volumes mudaram durante a pausa.")
        try:
            self.request("/api/v1/health", 200)
        except (URLError, http.client.RemoteDisconnected, ConnectionResetError):
            pass
        else:
            raise RuntimeError("A API continuou disponível durante a pausa.")
        print("Pausa: zero containers em execução, API indisponível e três volumes preservados.", flush=True)
        self.action("resume")
        self.health()
        require(self.snapshot(attachment) == baseline, "O estado mudou na retomada.")
        print("Retomada: mesma conversa, anexo com mesmo SHA-256, cookie original, histórico e ID Hermes.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prova integrada local da issue #2 com dados fictícios.")
    parser.add_argument("inventory", type=Path)
    parser.add_argument("stack_dir", type=Path)
    parser.add_argument("env_file", type=Path)
    parser.add_argument("--ansible", default="ansible-playbook")
    args = parser.parse_args()
    Acceptance(args.inventory, args.stack_dir, args.env_file, args.ansible).run()
