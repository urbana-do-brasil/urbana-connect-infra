import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


REPLY = "Resposta fictícia do teste integrado da Urbana."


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
        message = {"role": "assistant", "content": REPLY}
        if request.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for delta, reason in ((message, None), ({}, "stop")):
                frame = dict(base, object="chat.completion.chunk", choices=[
                    {"index": 0, "delta": delta, "finish_reason": reason},
                ])
                self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        self.send_json(dict(base, object="chat.completion", choices=[
            {"index": 0, "message": message, "finish_reason": "stop"},
        ], usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}))

    def send_json(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 18086), ModelFixtureHandler).serve_forever()
