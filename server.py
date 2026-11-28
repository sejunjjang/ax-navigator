#!/usr/bin/env python3
"""AX Navigator 로컬 서버.

index.html을 제공하고, 진단 프롬프트를 Genspark LLM 프록시(OpenAI 호환)로 중계한다.
API 키는 서버 프로세스에만 있고 브라우저로 전달되지 않는다.

실행:  python3 server.py   (기본 http://127.0.0.1:8765)
환경 변수: AX_PORT, AX_MODEL, AX_MAX_TOKENS, AX_LLM_URL, GSK_API_KEY
"""
import json
import os
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
HOST = "127.0.0.1"
PORT = int(os.environ.get("AX_PORT", "8765"))
MODEL = os.environ.get("AX_MODEL", "claude-sonnet-5-5")
LLM_URL = os.environ.get("AX_LLM_URL", "https://www.genspark.ai/api/llm_proxy/v1/chat/completions")
MAX_TOKENS = int(os.environ.get("AX_MAX_TOKENS", "16000"))
MAX_BODY = 200 * 1024
SYSTEM = ("마크다운 기호(#, *, |, 백틱)를 쓰지 말고 일반 텍스트로 작성하세요. "
          "제목은 '1. 경영진 요약'처럼 번호를 붙이고, 항목은 '- '로 시작하세요.")


def find_key():
    key = os.environ.get("GSK_API_KEY", "").strip()
    if key:
        return key
    paths = [os.environ.get("GSK_CONFIG", ""), os.path.expanduser("~/.genspark-tool-cli/config.json")]
    for path in paths:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(cfg, dict):
            for name in ("api_key", "apiKey", "GSK_API_KEY"):
                val = cfg.get(name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


API_KEY = find_key()


def call_llm(prompt):
    payload = json.dumps({
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(LLM_URL, data=payload, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + API_KEY,
    })
    try:
        with urllib.request.urlopen(req, timeout=240) as res:
            body = res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("AI 서비스 오류 (HTTP %d): %s" % (e.code, detail))
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError("AI 서비스에 연결하지 못했습니다: %s" % e)
    try:
        choice = json.loads(body)["choices"][0]
        text = choice["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise RuntimeError("AI 응답 형식을 해석하지 못했습니다.")
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("AI 응답 본문이 비어 있습니다.")
    # 길이 제한으로 끊긴 응답은 완성본처럼 보이지 않도록 호출자에게 알린다.
    return text.strip(), choice.get("finish_reason") in ("length", "max_tokens")


class Handler(BaseHTTPRequestHandler):
    server_version = "AXNavigator/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def send_json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def host_ok(self):
        # 다른 사이트가 DNS 리바인딩으로 이 서버를 호출하는 것을 막는다.
        return self.headers.get("Host", "") in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)

    def do_GET(self):
        if not self.host_ok():
            return self.send_json(403, {"error": "허용되지 않은 Host입니다."})
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(ROOT, "index.html"), "rb") as f:
                    data = f.read()
            except OSError:
                return self.send_json(500, {"error": "index.html을 찾을 수 없습니다."})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        elif path == "/api/health":
            self.send_json(200, {"ok": True, "ai": bool(API_KEY), "model": MODEL})
        else:
            self.send_json(404, {"error": "찾을 수 없습니다."})

    def do_POST(self):
        if not self.host_ok():
            return self.send_json(403, {"error": "허용되지 않은 Host입니다."})
        if self.path.split("?", 1)[0] != "/api/analyze":
            return self.send_json(404, {"error": "찾을 수 없습니다."})
        # JSON 본문만 받는다. 다른 출처의 페이지는 사전 요청(preflight)에서 차단된다.
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self.send_json(415, {"error": "Content-Type은 application/json이어야 합니다."})
        origin = self.headers.get("Origin")
        if origin and origin not in ("http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT):
            return self.send_json(403, {"error": "허용되지 않은 출처입니다."})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.send_json(411, {"error": "Content-Length가 필요합니다."})
        if length <= 0 or length > MAX_BODY:
            return self.send_json(413, {"error": "요청 본문 크기가 허용 범위를 벗어났습니다."})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            prompt = body["prompt"]
        except (ValueError, KeyError, TypeError):
            return self.send_json(400, {"error": "요청 형식이 올바르지 않습니다."})
        if not isinstance(prompt, str) or not prompt.strip():
            return self.send_json(400, {"error": "prompt가 비어 있습니다."})
        if not API_KEY:
            return self.send_json(503, {"error": "Genspark API 키를 찾지 못했습니다. GSK_API_KEY를 설정하거나 gsk login을 실행하세요."})
        try:
            text, truncated = call_llm(prompt)
        except RuntimeError as e:
            return self.send_json(502, {"error": str(e)})
        self.send_json(200, {"text": text, "model": MODEL, "truncated": truncated})


def main():
    try:
        httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as e:
        sys.exit("포트 %d를 열 수 없습니다: %s (AX_PORT로 다른 포트를 지정하세요)" % (PORT, e))
    print("AX Navigator: http://%s:%d  (모델 %s, AI %s)" % (HOST, PORT, MODEL, "사용 가능" if API_KEY else "키 없음"), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
