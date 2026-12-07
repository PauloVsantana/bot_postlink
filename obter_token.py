"""
Gera o LINKEDIN_TOKEN e o PERSON_URN (rode uma vez, e de novo a cada ~60 dias).

Pré-requisito no app (https://www.linkedin.com/developers/apps):
  - Products: "Share on LinkedIn" e "Sign In with LinkedIn using OpenID Connect"
  - Auth > Authorized redirect URLs: http://localhost:8000/callback
  - LINKEDIN_CLIENT_ID e LINKEDIN_CLIENT_SECRET no .env
"""
import os
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from dotenv import load_dotenv

load_dotenv()
CLIENT_ID = os.environ["LINKEDIN_CLIENT_ID"]
CLIENT_SECRET = os.environ["LINKEDIN_CLIENT_SECRET"]
REDIRECT_URI = "http://localhost:8000/callback"
STATE = secrets.token_urlsafe(16)
resultado = {}


class Callback(BaseHTTPRequestHandler):
    def do_GET(self):
        qs = parse_qs(urlparse(self.path).query)
        if qs.get("state", [""])[0] == STATE and "code" in qs:
            resultado["code"] = qs["code"][0]
            msg = "Pronto! Pode fechar esta aba e voltar ao terminal."
        else:
            resultado["erro"] = qs.get("error_description", ["resposta inválida"])[0]
            msg = f"Erro: {resultado['erro']}"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(msg.encode())

    def log_message(self, *args):
        pass


url = "https://www.linkedin.com/oauth/v2/authorization?" + urlencode({
    "response_type": "code",
    "client_id": CLIENT_ID,
    "redirect_uri": REDIRECT_URI,
    "scope": "openid profile w_member_social",
    "state": STATE,
})
print("Abrindo o navegador para autorizar...\n", url)
webbrowser.open(url)

servidor = HTTPServer(("localhost", 8000), Callback)
while not resultado:
    servidor.handle_request()

if "erro" in resultado:
    raise SystemExit(f"Autorização falhou: {resultado['erro']}")

tok = requests.post("https://www.linkedin.com/oauth/v2/accessToken", data={
    "grant_type": "authorization_code",
    "code": resultado["code"],
    "redirect_uri": REDIRECT_URI,
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
}, timeout=30)
tok.raise_for_status()
dados = tok.json()
access_token = dados["access_token"]

info = requests.get("https://api.linkedin.com/v2/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
info.raise_for_status()
sub = info.json()["sub"]

dias = dados.get("expires_in", 0) // 86400
print(f"\nCole no seu .env (token expira em ~{dias} dias):\n")
print(f"LINKEDIN_TOKEN={access_token}")
print(f"PERSON_URN=urn:li:person:{sub}")
