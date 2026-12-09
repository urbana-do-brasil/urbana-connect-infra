import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


REPLY = "Resposta fictícia do teste integrado da Urbana."
HANDOFF_REQUEST = "QA-RETOMADA: quero atendimento humano"
FOLLOW_UP = "QA-RETOMADA: qual foi o identificador combinado?"


def fixture_completion(request):
    messages = request.get("messages", [])
    latest = next((message for message in reversed(messages)
                   if message.get("role") in {"user", "tool"}), {})
    if latest.get("role") != "user":
        return {"role": "assistant", "content": REPLY}, "stop"
    question = latest.get("content")
    if isinstance(question, list):
        question = "\n".join(part.get("text", "") for part in question if isinstance(part, dict))
    if not isinstance(question, str):
        return {"role": "assistant", "content": REPLY}, "stop"
    tools = {tool.get("function", {}).get("name") for tool in request.get("tools", [])}
    handoff_tool = "request_human_handoff"
    if HANDOFF_REQUEST in question and tools.intersection({handoff_tool, "tool_call"}):
        arguments = {"reason": "Atendimento humano solicitado no teste."}
        if handoff_tool not in tools:
            arguments = {"calls": [{"name": handoff_tool, "arguments": arguments}]}
            handoff_tool = "tool_call"
        call = {"id": "call_qa_retomada", "type": "function",
                "function": {"name": handoff_tool, "arguments": json.dumps(arguments)}}
        return {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
    if FOLLOW_UP in question:
        for message in reversed(messages[:-1]):
            if message.get("role") != "assistant" or not isinstance(message.get("content"), str):
                continue
            match = re.search(r"Identificador confirmado: (PROVA-[A-F0-9]{6})\b", message["content"])
            if match:
                return {"role": "assistant", "content": f"O identificador é {match[1]}."}, "stop"
    return {"role": "assistant", "content": REPLY}, "stop"


class ModelFixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path != "/v1/models":
            self.send_error(404)
            return
        self.send_json({"object": "list", "data": []})

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        base = {"id": "chatcmpl-urbana-fixture", "created": 1700000000, "model": request["model"]}
        message, finish = fixture_completion(request)
        if request.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if finish == "tool_calls":
                message["tool_calls"][0]["index"] = 0
            for delta, reason in ((message, None), ({}, finish)):
                frame = dict(base, object="chat.completion.chunk", choices=[
                    {"index": 0, "delta": delta, "finish_reason": reason},
                ])
                self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        self.send_json(dict(base, object="chat.completion", choices=[
            {"index": 0, "message": message, "finish_reason": finish},
        ], usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}))

    def send_json(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 18086), ModelFixtureHandler).serve_forever()
