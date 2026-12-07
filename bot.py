"""
Bot do Telegram que publica no LinkedIn e lembra a rotina de posts.

Só responde ao chat em MEU_CHAT_ID; qualquer outra pessoa é ignorada.

Postar:
  /postar        texto e/ou imagem/PDF/vídeo -> /pronto -> senha -> POSTADO
  /postarideia   ideia pronta do banco, com imagem gerada -> senha -> POSTADO
  /carrossel     várias imagens viram um PDF (post de documento) -> /pronto -> senha
Extras num rascunho:
  /link URL      publica a URL como 1º comentário (/link github usa GITHUB_URL)
  /agendar ter 07:45   em vez de publicar agora, agenda (depois da senha)
  /musica        transforma a imagem do rascunho num vídeo com música
Agenda: /agendados, /desagendar N
Banco de ideias (banco.json): /ideia, /ideias, /novaideia Tema | texto, /apagarideia N
Outros: /rotina, /status, /cancelar, /meuid (só antes de configurar MEU_CHAT_ID).

Músicas: pasta musicas/ (veja musicas/LEIA-ME.txt).
"""
import hmac
import io
import json
import logging
import os
import random
import re
import subprocess
import tempfile
import threading
import time
import uuid
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
import telebot
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont
from telebot.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

load_dotenv()

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
MEU_CHAT_ID = int(os.environ.get("MEU_CHAT_ID", "0"))
SENHA_POST = os.environ["SENHA_POST"]
LINKEDIN_TOKEN = os.environ["LINKEDIN_TOKEN"]
PERSON_URN = os.environ["PERSON_URN"]  # urn:li:person:XXXX
# Versão da API no formato YYYYMM. Cada versão vale ~1 ano: atualize se der erro de versão.
LINKEDIN_VERSION = os.environ.get("LINKEDIN_VERSION", "202610")
LEMBRETES_ATIVOS = os.environ.get("LEMBRETES", "1") != "0"
RODAPE = os.environ.get("RODAPE_IMAGEM", "Paulo Vinicius Santana · NOC e N2")
GITHUB_URL = os.environ.get("GITHUB_URL", "")
DURACAO_VIDEO = int(os.environ.get("DURACAO_VIDEO", "15"))
# Usados para descobrir quando o token vence (opcionais; sem eles vale LINKEDIN_TOKEN_EXPIRA)
CLIENT_ID = os.environ.get("LINKEDIN_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("LINKEDIN_CLIENT_SECRET", "")
TOKEN_EXPIRA = os.environ.get("LINKEDIN_TOKEN_EXPIRA", "")  # AAAA-MM-DD, impresso pelo obter_token.py

API = "https://api.linkedin.com/rest"
MAX_TENTATIVAS = 5
BLOQUEIO_SEG = 15 * 60
BRASILIA = timezone(timedelta(hours=-3))  # Brasil sem horário de verão desde 2019
PASTA = Path(__file__).parent
BANCO_ARQ = PASTA / "banco.json"
AGENDA_ARQ = PASTA / "agendados.json"
AGENDA_DIR = PASTA / "agendados"
MUSICAS_DIR = PASTA / "musicas"

EXT_IMAGEM = {".jpg", ".jpeg", ".png", ".gif"}
EXT_DOCUMENTO = {".pdf", ".doc", ".docx", ".ppt", ".pptx"}
EXT_VIDEO = {".mp4", ".mov"}
EXT_MUSICA = {".mp3", ".wav", ".m4a", ".ogg", ".aac"}
DIAS_SEMANA = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot_linkedin")
bot = telebot.TeleBot(TELEGRAM_TOKEN)


class LinkedInErro(Exception):
    pass


def agora() -> datetime:
    return datetime.now(BRASILIA)


def fmt_data(d: datetime) -> str:
    return f"{DIAS_SEMANA[d.weekday()]} {d:%d/%m} às {d:%H:%M}"


# ---------------------------------------------------------------- segurança
_falhas = {"n": 0, "bloqueado_ate": 0.0}


def autorizado(message) -> bool:
    return MEU_CHAT_ID != 0 and message.chat.id == MEU_CHAT_ID


def checar_senha(senha: str) -> tuple[bool, str]:
    agora_s = time.time()
    if agora_s < _falhas["bloqueado_ate"]:
        minutos = int((_falhas["bloqueado_ate"] - agora_s) // 60) + 1
        return False, f"Bloqueado por excesso de tentativas. Tente em {minutos} min."
    if hmac.compare_digest(senha.encode(), SENHA_POST.encode()):
        _falhas["n"] = 0
        return True, ""
    _falhas["n"] += 1
    if _falhas["n"] >= MAX_TENTATIVAS:
        _falhas["n"] = 0
        _falhas["bloqueado_ate"] = agora_s + BLOQUEIO_SEG
        return False, "Senha incorreta. Bloqueado por 15 min."
    return False, f"Senha incorreta ({_falhas['n']}/{MAX_TENTATIVAS}). Envie de novo ou /cancelar."


def apagar(message):
    """Remove a mensagem que contém a senha."""
    try:
        bot.delete_message(message.chat.id, message.message_id)
    except Exception as e:  # mensagem antiga demais, etc.
        log.warning("Não consegui apagar a mensagem: %s", e)


TIPOS_TODOS = ["text", "photo", "document", "audio", "video", "voice", "sticker",
               "animation", "video_note", "location", "contact"]


@bot.message_handler(func=lambda m: not autorizado(m), content_types=TIPOS_TODOS)
def ignorar_estranhos(message):
    """Registrado primeiro: quem não é o dono não recebe resposta nenhuma.
    Exceção: /meuid enquanto MEU_CHAT_ID ainda não foi configurado."""
    if MEU_CHAT_ID == 0 and (message.text or "").startswith("/meuid"):
        bot.reply_to(message, f"Seu chat ID: {message.chat.id}\nColoque MEU_CHAT_ID={message.chat.id} no .env e reinicie.")


# ---------------------------------------------------------------- LinkedIn
def _headers() -> dict:
    return {
        "Authorization": f"Bearer {LINKEDIN_TOKEN}",
        "LinkedIn-Version": LINKEDIN_VERSION,
        "X-Restli-Protocol-Version": "2.0.0",
    }


_RESERVADOS = re.compile(r"([\\|{}@\[\]()<>*_~#])")


def formatar_texto(texto: str) -> str:
    """O campo commentary usa o formato 'little text': caracteres como ( ) [ ] @ # _
    precisam de escape, senão o post falha ou sai cortado. Hashtags viram links."""
    partes = re.split(r"(#[^\W_]+)", texto)
    saida = []
    for p in partes:
        if re.fullmatch(r"#[^\W_]+", p):
            saida.append("{hashtag|\\#|" + p[1:] + "}")
        else:
            saida.append(_RESERVADOS.sub(r"\\\1", p))
    return "".join(saida)


def _checar(resp: requests.Response, etapa: str):
    if resp.status_code == 401:
        raise LinkedInErro(f"{etapa}: token do LinkedIn inválido ou expirado. Rode o obter_token.py de novo.")
    if resp.status_code >= 400:
        raise LinkedInErro(f"{etapa} falhou ({resp.status_code}): {resp.text[:500]}")


def upload_arquivo(caminho: str, tipo: str) -> str:
    """tipo: 'images', 'documents' ou 'videos'. Retorna o URN do asset."""
    if tipo == "videos":
        return upload_video(caminho)
    r = requests.post(
        f"{API}/{tipo}?action=initializeUpload",
        json={"initializeUploadRequest": {"owner": PERSON_URN}},
        headers=_headers(),
        timeout=30,
    )
    _checar(r, "Iniciar upload")
    valor = r.json()["value"]
    urn = valor["image"] if tipo == "images" else valor["document"]

    with open(caminho, "rb") as f:
        up = requests.put(
            valor["uploadUrl"],
            data=f,
            headers={"Authorization": f"Bearer {LINKEDIN_TOKEN}"},
            timeout=180,
        )
    _checar(up, "Envio do arquivo")
    _aguardar_processamento(urn, tipo)
    return urn


def upload_video(caminho: str) -> str:
    """Upload em partes da API de vídeos: initialize -> PUT de cada parte -> finalize."""
    tamanho = os.path.getsize(caminho)
    r = requests.post(
        f"{API}/videos?action=initializeUpload",
        json={"initializeUploadRequest": {"owner": PERSON_URN, "fileSizeBytes": tamanho,
                                          "uploadCaptions": False, "uploadThumbnail": False}},
        headers=_headers(),
        timeout=30,
    )
    _checar(r, "Iniciar upload do vídeo")
    valor = r.json()["value"]
    urn = valor["video"]
    etags = []
    with open(caminho, "rb") as f:
        for parte in valor["uploadInstructions"]:
            f.seek(parte["firstByte"])
            dados = f.read(parte["lastByte"] - parte["firstByte"] + 1)
            up = requests.put(parte["uploadUrl"], data=dados,
                              headers={"Content-Type": "application/octet-stream"}, timeout=300)
            _checar(up, "Envio do vídeo")
            etags.append(up.headers.get("etag", "").strip('"'))
    fim = requests.post(
        f"{API}/videos?action=finalizeUpload",
        json={"finalizeUploadRequest": {"video": urn, "uploadToken": valor.get("uploadToken", ""),
                                        "uploadedPartIds": etags}},
        headers=_headers(),
        timeout=60,
    )
    _checar(fim, "Finalizar vídeo")
    _aguardar_processamento(urn, "videos", limite_seg=240)
    return urn


def _aguardar_processamento(urn: str, tipo: str, limite_seg: int = 60):
    """Espera o LinkedIn terminar de processar o arquivo antes de criar o post."""
    fim = time.time() + limite_seg
    while time.time() < fim:
        r = requests.get(f"{API}/{tipo}/{quote(urn, safe='')}", headers=_headers(), timeout=30)
        if r.ok:
            status = r.json().get("status")
            if status == "AVAILABLE":
                return
            if status == "PROCESSING_FAILED":
                raise LinkedInErro("O LinkedIn não conseguiu processar o arquivo.")
        time.sleep(4)
    log.warning("Arquivo %s ainda processando; tentando publicar mesmo assim.", urn)


def publicar(texto: str, asset_urn: str | None = None, titulo: str = "") -> tuple[str, str]:
    """Cria o post. Retorna (link, urn do post)."""
    payload = {
        "author": PERSON_URN,
        "commentary": formatar_texto(texto),
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    if asset_urn:
        payload["content"] = {"media": {"id": asset_urn, "title": titulo}}

    r = requests.post(f"{API}/posts", json=payload, headers=_headers(), timeout=30)
    _checar(r, "Publicar post")
    post_urn = r.headers.get("x-restli-id", "")
    link = f"https://www.linkedin.com/feed/update/{post_urn}/" if post_urn else "(link indisponível)"
    return link, post_urn


def comentar(post_urn: str, texto: str):
    r = requests.post(
        f"{API}/socialActions/{quote(post_urn, safe='')}/comments",
        json={"actor": PERSON_URN, "object": post_urn, "message": {"text": texto}},
        headers=_headers(),
        timeout=30,
    )
    _checar(r, "Comentar")


def validade_token() -> datetime | None:
    """Quando o token vence: pergunta ao LinkedIn (precisa de CLIENT_ID/SECRET) ou usa LINKEDIN_TOKEN_EXPIRA."""
    if CLIENT_ID and CLIENT_SECRET:
        try:
            r = requests.post("https://www.linkedin.com/oauth/v2/introspectToken",
                              data={"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "token": LINKEDIN_TOKEN},
                              timeout=20)
            dados = r.json() if r.ok else {}
            if dados.get("expires_at"):
                return datetime.fromtimestamp(int(dados["expires_at"]), BRASILIA)
        except Exception as e:
            log.warning("Não consegui consultar a validade do token: %s", e)
    if TOKEN_EXPIRA:
        try:
            return datetime.fromisoformat(TOKEN_EXPIRA).replace(tzinfo=BRASILIA)
        except ValueError:
            log.warning("LINKEDIN_TOKEN_EXPIRA inválido (use AAAA-MM-DD): %s", TOKEN_EXPIRA)
    return None


# ---------------------------------------------------------------- banco de ideias
IDEIAS_PADRAO = [
    ("Bastidores", "Às 2h da manhã, 340 clientes caíram ao mesmo tempo. O problema não era a fibra."),
    ("Ferramenta", "O NOC passava 1 hora por dia conferindo O.S. atrasadas na mão. Fiz um painel que faz isso sozinho."),
    ("Resultado do NOC", "SLA de 98,9% não acontece por sorte. Três hábitos do nosso NOC que seguraram esse número."),
    ("Técnico", "Sinal de ONU em -27 dBm: está bom ou não? Guia rápido para o N1 não abrir O.S. à toa."),
    ("Bastidores", "Uma OLT cheia de ONUs em LOS de clientes que já cancelaram. Quanto isso custa em porta PON."),
    ("Carreira", "Passei 9 anos em logística e estoque antes de entrar em telecom. Levo isso para o NOC até hoje."),
    ("Pergunta", "Qual é o maior vilão do SLA no seu provedor: rompimento, agenda do técnico ou falta de material?"),
    ("Ferramenta", "O técnico em campo não precisa ligar para o NOC para saber o sinal da ONU. Ele pergunta ao bot."),
    ("Bastidores", "Passagem de turno mal feita derruba SLA. Como a gente passa o plantão no NOC."),
    ("Liderança", "Liderei um N1 com mais de 70 pessoas. O que eu faria diferente no treinamento."),
    ("Bastidores", "Domingo e feriado é onde a escala quebra. Como resolvi as folgas compensatórias com um sistema simples."),
    ("Ferramenta", "Cliente offline é cliente que vai ligar. Montei uma fila para a central ligar antes dele."),
    ("Técnico", "Atenuação alta na PON nem sempre é fibra rompida. Os lugares onde eu olho primeiro."),
    ("Técnico", "OSPF no MikroTik: o erro de configuração que mais aparece em provedor pequeno."),
    ("Liderança", "Feedback no plantão da madrugada: como falar com quem está cansado sem desmotivar."),
    ("Ferramenta", "Um script curto em Python que economiza tempo do time todo dia."),
    ("Carreira", "Por que tirei MTCNA e MTCRE e o que mudou no meu dia a dia no NOC."),
    ("Bastidores", "O chamado mais estranho que o NOC já recebeu e o que ele ensinou sobre atendimento."),
    ("Frase", "SLA de 98,9% não é sorte. É processo, gente treinada e alguém olhando o painel às 3h da manhã."),
    ("Frase", "Rompimento não escolhe horário. O NOC também não."),
    ("Frase", "Antes de perguntar onde rompeu, pergunte o que esses clientes têm em comum."),
    ("Frase", "Todo script que eu escrevo começou com uma tarefa chata que alguém fazia na mão."),
    ("Frase", "Liderar um N1 de 70 pessoas me ensinou: treinamento bom é o que vira hábito no dia seguinte."),
    ("Frase", "Do estoque ao NOC: organização é a mesma, só muda o que a gente conta."),
    ("Frase", "Cliente offline é cliente que vai ligar. Melhor ligar antes."),
    ("Frase", "Automação boa é a que o time usa sem perceber que ela existe."),
    ("Frase", "Passagem de turno é onde o incidente some ou é resolvido."),
    ("Frase", "MTCNA e MTCRE na parede. OSPF rodando na rede."),
    ("Frase", "Um bom painel responde a pergunta antes de alguém fazer."),
    ("Frase", "Escala justa é a que ninguém precisa reclamar no grupo."),
]

PERGUNTA_FINAL = {
    "Bastidores": "Já passou por algo parecido no seu NOC? Conta nos comentários.",
    "Ferramenta": "Que tarefa repetitiva do seu time você automatizaria primeiro?",
    "Resultado do NOC": "Qual indicador você mais acompanha no seu NOC?",
    "Técnico": "Qual valor de referência vocês usam aí?",
    "Carreira": "Qual experiência fora da área mais te ajudou na carreira?",
    "Liderança": "O que funcionou no treinamento do seu time?",
    "Frase": "Concorda? Comenta aí.",
    "Pergunta": "",
}
HASHTAGS = {
    "Ferramenta": "#NOC #Telecom #Python #Automação",
    "Técnico": "#NOC #FTTH #MikroTik #Telecom",
    "Liderança": "#NOC #Liderança #Telecom",
    "Carreira": "#Carreira #Telecom #NOC",
}

_lock_banco = threading.Lock()


def carregar_banco() -> dict:
    if BANCO_ARQ.exists():
        try:
            return json.loads(BANCO_ARQ.read_text(encoding="utf-8"))
        except Exception:
            log.exception("banco.json inválido; usando o padrão (o arquivo antigo foi mantido como .bak)")
            BANCO_ARQ.replace(BANCO_ARQ.with_suffix(".json.bak"))
    banco = {"ideias": [{"tema": t, "texto": x, "usada": False} for t, x in IDEIAS_PADRAO], "ultimo_post": ""}
    BANCO_ARQ.write_text(json.dumps(banco, ensure_ascii=False, indent=2), encoding="utf-8")
    return banco


banco = carregar_banco()


def salvar_banco():
    with _lock_banco:
        BANCO_ARQ.write_text(json.dumps(banco, ensure_ascii=False, indent=2), encoding="utf-8")


def escolher_ideia(temas=None, aleatoria=True, excluir=None) -> int | None:
    """Prefere ideias ainda não usadas e dos temas pedidos."""
    ideias = banco["ideias"]
    if not ideias:
        return None
    todos = [i for i in range(len(ideias)) if i != excluir] or list(range(len(ideias)))
    livres = [i for i in todos if not ideias[i]["usada"]]
    for grupo in ([i for i in livres if temas and ideias[i]["tema"] in temas], livres, todos):
        if grupo:
            return random.choice(grupo) if aleatoria else grupo[0]
    return None


def montar_post(item: dict) -> str:
    pergunta = PERGUNTA_FINAL.get(item["tema"], "O que você acha? Conta nos comentários.")
    tags = HASHTAGS.get(item["tema"], "#NOC #Telecom #FTTH")
    return "\n\n".join(p for p in (item["texto"], pergunta, tags) if p)


# ---------------------------------------------------------------- imagem (mesmo visual da página)
ESTILOS = [
    # nome, degradê a->b, destaque (ac), destaque 2 (ac2), cor do texto (ink), fundo (decor), neon (glow), sombra
    {"nome": "Azul NOC", "a": "#0a1a3c", "b": "#1764b8", "ac": "#2fd27a", "ink": "#ffffff", "decor": "rede"},
    {"nome": "Grafite", "a": "#101418", "b": "#2b3340", "ac": "#ff6b6b", "ink": "#ffffff", "decor": "rede"},
    {"nome": "Branco limpo", "a": "#ffffff", "b": "#e7f1ff", "ac": "#1fa8f5", "ink": "#0b1630", "decor": "rede"},
    {"nome": "Roxo e rosa", "a": "#3b1d6e", "b": "#d6336c", "ac": "#ffc93c", "ink": "#ffffff", "decor": "rede"},
    {"nome": "Verde floresta", "a": "#063b2e", "b": "#0e8a5f", "ac": "#ffd166", "ink": "#ffffff", "decor": "rede"},
    # temas neon / anos 80 / praia
    {"nome": "Pôr do sol neon", "a": "#1a0533", "b": "#ff3c7d", "ac": "#ffd23f", "ac2": "#ff3c7d", "ink": "#ffffff", "decor": "synth", "glow": True},
    {"nome": "Verde neon", "a": "#020f08", "b": "#05301b", "ac": "#39ff14", "ink": "#eafff0", "decor": "rede", "glow": True},
    {"nome": "Azul neon", "a": "#01061a", "b": "#0a2463", "ac": "#00e5ff", "ac2": "#3d5afe", "ink": "#ffffff", "decor": "scan", "glow": True},
    {"nome": "Verde piscina", "a": "#8ff7ea", "b": "#00bfae", "ac": "#ff2e88", "ink": "#022b29", "decor": "ondas"},
    {"nome": "Rosa flamingo", "a": "#ffd1e3", "b": "#ff5fa2", "ac": "#6a11cb", "ink": "#2a0420", "decor": "ondas"},
    {"nome": "Night drive", "a": "#0d0221", "b": "#3a0a6b", "ac": "#ff2bd6", "ac2": "#00f0ff", "ink": "#ffffff", "decor": "synth", "glow": True},
    {"nome": "Laranja sunset", "a": "#ff6a00", "b": "#8a0030", "ac": "#ffe66d", "ac2": "#ffffff", "ink": "#ffffff", "decor": "synth", "sombra": True},
    {"nome": "Cyber magenta", "a": "#0b0221", "b": "#1b0a3c", "ac": "#ff00a0", "ac2": "#00f0ff", "ink": "#ffffff", "decor": "scan", "glow": True},
    {"nome": "Praia", "a": "#fff3dc", "b": "#ffbf86", "ac": "#ff5e7e", "ink": "#3a1c0b", "decor": "ondas"},
    {"nome": "Lima elétrico", "a": "#0b0b0b", "b": "#1d2a08", "ac": "#c6ff00", "ink": "#ffffff", "decor": "rede", "glow": True},
    {"nome": "Oceano", "a": "#003b57", "b": "#00a5a5", "ac": "#ffd166", "ink": "#ffffff", "decor": "ondas", "sombra": True},
]
_FONTES_BOLD = ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
_FONTES_REG = ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]


def _fonte(lista, tamanho):
    for caminho in lista:
        if os.path.exists(caminho):
            return ImageFont.truetype(caminho, tamanho)
    return ImageFont.load_default(tamanho)


def _quebrar(draw, texto, fonte, largura):
    linhas = []
    for par in texto.split("\n"):
        linha = ""
        for palavra in par.split():
            teste = f"{linha} {palavra}".strip()
            if draw.textlength(teste, font=fonte) > largura and linha:
                linhas.append(linha)
                linha = palavra
            else:
                linha = teste
        linhas.append(linha)
    return linhas


def _rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def _degrade(Z, a, b, angulo=45):
    lado = int(Z * 1.415) + 2
    mascara = Image.linear_gradient("L").resize((lado, lado)).rotate(angulo)
    corte = (lado - Z) // 2
    mascara = mascara.crop((corte, corte, corte + Z, corte + Z))
    return Image.composite(Image.new("RGB", (Z, Z), b), Image.new("RGB", (Z, Z), a), mascara)


def _decor_rede(d, Z, s, ac):
    semente = 7

    def rnd():
        nonlocal semente
        semente = semente * 16807 % 2147483647
        return semente / 2147483647

    pts = [(rnd() * Z, rnd() * Z) for _ in range(34)]
    claro = s["ink"] != "#ffffff" and s["ink"] != "#eafff0"
    cor_linha = (11, 22, 48, 26) if claro else ((*ac, 45) if s.get("glow") else (255, 255, 255, 31))
    for i, a in enumerate(pts):
        for b in pts[i + 1:]:
            if ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5 < 230:
                d.line([a, b], fill=cor_linha, width=2)
    for x, y in pts:
        d.ellipse([x - 4, y - 4, x + 4, y + 4], fill=ac + (255,))


def _decor_synth(camada, Z, ac, ac2):
    """Sol listrado no canto e grade em perspectiva embaixo (estilo anos 80)."""
    cx, cy, r = 860, 170, 135
    sol = _degrade(2 * r, ac, ac2, angulo=0).convert("RGBA")  # vertical: ac em cima, ac2 embaixo
    mascara = Image.new("L", (2 * r, 2 * r), 0)
    dm = ImageDraw.Draw(mascara)
    dm.ellipse([0, 0, 2 * r - 1, 2 * r - 1], fill=235)
    y, faixa = r, 6  # listras que engrossam na metade de baixo
    while y < 2 * r:
        dm.rectangle([0, y, 2 * r, y + faixa], fill=0)
        y += faixa + 22
        faixa += 3
    camada.paste(sol, (cx - r, cy - r), mascara)

    d = ImageDraw.Draw(camada)
    horizonte, cor = 790, (*ac2, 110)
    d.rectangle([0, horizonte, Z, Z], fill=(0, 0, 0, 55))
    for k in range(1, 12):
        y = horizonte + int((k / 11) ** 2 * (Z - horizonte))
        d.line([(0, y), (Z, y)], fill=cor, width=2)
    for x in range(-1600, Z + 1601, 160):
        d.line([(Z / 2, horizonte), (x, Z)], fill=cor, width=2)
    d.line([(0, horizonte), (Z, horizonte)], fill=(*ac, 200), width=3)


def _decor_ondas(d, Z, ac, ink):
    import math
    for k in range(8):
        base = 860 + k * 30
        pts = [(x, base + 16 * math.sin(x / 95 + k * 0.7)) for x in range(0, Z + 10, 10)]
        d.line(pts, fill=(*ac, 120 - k * 10), width=4)
    for k in range(4):
        base = 70 + k * 26
        pts = [(x, base + 12 * math.sin(x / 80 + k)) for x in range(500, Z + 10, 10)]
        d.line(pts, fill=(*ink, 40), width=3)


def _decor_scan(d, Z, ac, ac2):
    for y in range(0, Z, 6):
        d.line([(0, y), (Z, y)], fill=(255, 255, 255, 10), width=1)
    for i, cor in enumerate((ac, ac2, ac)):
        o = i * 44
        d.polygon([(640 + o, 0), (670 + o, 0), (Z, 410 - o), (Z, 380 - o)], fill=(*cor, 210))
    d.rectangle([0, Z - 14, Z, Z], fill=(*ac, 200))


def gerar_imagem(texto: str, estilo: int | None = None) -> bytes:
    """Cartão 1080x1080. estilo = índice em ESTILOS (None = sorteado). Retorna PNG."""
    from PIL import ImageFilter
    Z = 1080
    s = ESTILOS[random.randrange(len(ESTILOS)) if estilo is None else estilo % len(ESTILOS)]
    ink, ac = _rgb(s["ink"]), _rgb(s["ac"])
    ac2 = _rgb(s.get("ac2", s["ac"]))

    img = _degrade(Z, _rgb(s["a"]), _rgb(s["b"])).convert("RGBA")
    camada = Image.new("RGBA", (Z, Z), (0, 0, 0, 0))
    d = ImageDraw.Draw(camada)
    decor = s.get("decor", "rede")
    if decor == "synth":
        _decor_synth(camada, Z, ac, ac2)
    elif decor == "ondas":
        _decor_ondas(d, Z, ac, ink)
    elif decor == "scan":
        _decor_scan(d, Z, ac, ac2)
    else:
        _decor_rede(d, Z, s, ac)
    img = Image.alpha_composite(img, camada)

    # mede o texto
    medida = ImageDraw.Draw(img)
    texto = texto.strip() or "Escreva sua frase"
    tam = 78
    while True:
        f = _fonte(_FONTES_BOLD, tam)
        linhas = _quebrar(medida, texto, f, Z - 200)
        if len(linhas) * tam * 1.2 <= 520 or tam <= 36:
            break
        tam -= 4
    alt = tam * 1.18
    y0 = 560 - len(linhas) * alt / 2 + tam * 0.8
    f_aspas = _fonte(_FONTES_BOLD, 220)

    def escrever(dd, cor_texto, cor_aspas):
        dd.text((80, 300), "“", font=f_aspas, fill=cor_aspas, anchor="ls")
        for i, linha in enumerate(linhas):
            dd.text((100, y0 + i * alt), linha, font=f, fill=cor_texto, anchor="ls")

    if s.get("glow"):  # brilho neon: texto borrado na cor de destaque por baixo
        brilho = Image.new("RGBA", (Z, Z), (0, 0, 0, 0))
        escrever(ImageDraw.Draw(brilho), (*ac, 255), (*ac, 255))
        brilho = brilho.filter(ImageFilter.GaussianBlur(14))
        img = Image.alpha_composite(Image.alpha_composite(img, brilho), brilho)
    elif s.get("sombra"):
        sombra = Image.new("RGBA", (Z, Z), (0, 0, 0, 0))
        escrever(ImageDraw.Draw(sombra), (0, 0, 0, 140), (0, 0, 0, 0))
        sombra = sombra.filter(ImageFilter.GaussianBlur(6))
        img.alpha_composite(sombra, (3, 4))

    d = ImageDraw.Draw(img)
    escrever(d, ink, ac)
    d.rectangle([100, 880, 190, 888], fill=ac)
    d.text((100, 950), RODAPE, font=_fonte(_FONTES_REG, 34), fill=ink + (217,), anchor="ls")

    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- vídeo com música
def listar_musicas() -> list[Path]:
    if not MUSICAS_DIR.exists():
        return []
    return sorted(p for p in MUSICAS_DIR.iterdir() if p.suffix.lower() in EXT_MUSICA)


def nome_musica(p: Path) -> str:
    return p.stem.replace("_", " ").replace("-", " ").strip().capitalize()


def gerar_video(png: bytes, musica: Path) -> str:
    """Imagem com zoom lento + música -> MP4 (caminho de um arquivo temporário)."""
    import imageio_ffmpeg
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    pasta = tempfile.mkdtemp(prefix="botli_")
    img = os.path.join(pasta, "img.png")
    saida = os.path.join(pasta, "post.mp4")
    with open(img, "wb") as f:
        f.write(png)
    dur = DURACAO_VIDEO
    filtro = (
        f"[0:v]scale=2160:2160,zoompan=z='min(zoom+0.0006,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d=1:s=1080x1080:fps=30,format=yuv420p[v];"
        f"[1:a]afade=t=in:d=0.5,afade=t=out:st={max(dur - 2, 1)}:d=2[a]"
    )
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-loop", "1", "-framerate", "30", "-i", img,
           "-stream_loop", "-1", "-i", str(musica), "-filter_complex", filtro, "-map", "[v]", "-map", "[a]",
           "-t", str(dur), "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", saida]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode != 0 or not os.path.exists(saida):
        raise RuntimeError(f"ffmpeg falhou: {r.stderr[-400:]}")
    return saida


# ---------------------------------------------------------------- rascunho
# Um único usuário: um rascunho só.
# fase: None | "coletando" | "oferta" (ideia mostrada, aguardando botão) | "senha"
# arquivo: {"bytes"|"file_id"|"caminho": ..., "nome", "tipo", "titulo"?}
rascunho = {}


def zerar():
    arq = rascunho.get("arquivo")
    if arq and arq.get("temp") and os.path.exists(arq["caminho"]):
        try:
            os.remove(arq["caminho"])
        except OSError:
            pass
    t = rascunho.get("_timer")
    if t:
        t.cancel()
    rascunho.clear()
    rascunho.update(fase=None, modo="normal", textos=[], arquivo=None, imagens=[], ideia=None,
                    estilo=0, msg=None, imagem_base=None, link="", agendar=None, _timer=None)


zerar()


def texto_rascunho() -> str:
    return "\n\n".join(t for t in rascunho["textos"] if t).strip()


def trocar_arquivo(novo):
    antigo = rascunho.get("arquivo")
    if antigo and antigo.get("temp") and antigo is not novo and os.path.exists(antigo["caminho"]):
        try:
            os.remove(antigo["caminho"])
        except OSError:
            pass
    rascunho["arquivo"] = novo


def ler_bytes(arq: dict) -> bytes:
    if "bytes" in arq:
        return arq["bytes"]
    if "caminho" in arq:
        return Path(arq["caminho"]).read_bytes()
    return bot.download_file(bot.get_file(arq["file_id"]).file_path)


def anexo_da_mensagem(message):
    """Retorna (dict do anexo, erro)."""
    if message.content_type == "photo":
        return {"file_id": message.photo[-1].file_id, "nome": "imagem.jpg", "tipo": "images"}, ""
    if message.content_type == "video":
        v = message.video
        if v.file_size and v.file_size > 20 * 1024 * 1024:
            return None, "Vídeo maior que 20 MB (limite de download de bots do Telegram)."
        return {"file_id": v.file_id, "nome": v.file_name or "video.mp4", "tipo": "videos"}, ""
    doc = message.document
    nome = doc.file_name or "arquivo"
    ext = os.path.splitext(nome)[1].lower()
    if ext in EXT_IMAGEM:
        tipo = "images"
    elif ext in EXT_DOCUMENTO:
        tipo = "documents"
    elif ext in EXT_VIDEO:
        tipo = "videos"
    else:
        return None, f"Formato {ext or '?'} não suportado. Use JPG/PNG/GIF, PDF/DOC(X)/PPT(X) ou MP4/MOV."
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        return None, "Arquivo maior que 20 MB (limite de download de bots do Telegram)."
    return {"file_id": doc.file_id, "nome": nome, "tipo": tipo}, ""


CHECKLIST = (
    "Antes de mandar a senha, confira:\n"
    "• Nada de nome, CPF, telefone ou contrato de cliente\n"
    "• Nada de IP, senha, token ou mapa da rede\n"
    "• O gancho cabe antes do “ver mais”\n"
    "• Link vai no primeiro comentário (/link URL), não no texto"
)


def pedido_de_senha() -> str:
    extra = ""
    if rascunho["link"]:
        extra += f"\n🔗 1º comentário: {rascunho['link']}"
    if rascunho["agendar"]:
        extra += f"\n⏰ Será agendado para {fmt_data(datetime.fromisoformat(rascunho['agendar']))}"
        return f"{CHECKLIST}{extra}\n\n🔒 Envie a SENHA para confirmar o agendamento (ou /cancelar)."
    return f"{CHECKLIST}{extra}\n\n🔒 Envie a SENHA para publicar agora (ou /agendar ter 07:45, ou /cancelar)."


# ---------------------------------------------------------------- prévia da ideia
def _eh_video() -> bool:
    return bool(rascunho["arquivo"]) and rascunho["arquivo"]["tipo"] == "videos"


def _teclado_ideia(direto: bool) -> InlineKeyboardMarkup:
    t = InlineKeyboardMarkup()
    linha1 = [] if direto else [InlineKeyboardButton("✅ Postar agora", callback_data="postar")]
    t.row(*linha1, InlineKeyboardButton("⏰ Agendar", callback_data="agendar"))
    if _eh_video():
        t.row(InlineKeyboardButton("🎵 Outra música", callback_data="video"),
              InlineKeyboardButton("🖼️ Voltar p/ imagem", callback_data="imagem"))
    else:
        t.row(InlineKeyboardButton("🔄 Outra ideia", callback_data="outra"),
              InlineKeyboardButton("🎵 Virar vídeo", callback_data="video"))
        t.row(InlineKeyboardButton("🎨 Trocar visual", callback_data="visual"),
              InlineKeyboardButton("🖌️ Escolher visual", callback_data="visuais"))
    t.row(InlineKeyboardButton("✏️ Editar texto", callback_data="editar"),
          InlineKeyboardButton("❌ Cancelar", callback_data="cancelar"))
    return t


def _teclado_visuais() -> InlineKeyboardMarkup:
    t = InlineKeyboardMarkup(row_width=2)
    atual = rascunho.get("estilo")
    t.add(*[InlineKeyboardButton(("● " if i == atual else "") + e["nome"], callback_data=f"est:{i}")
            for i, e in enumerate(ESTILOS)])
    t.row(InlineKeyboardButton("🎲 Aleatório", callback_data="est:rnd"),
          InlineKeyboardButton("↩️ Voltar", callback_data="voltar"))
    return t


def _teclado_musicas() -> InlineKeyboardMarkup:
    t = InlineKeyboardMarkup(row_width=2)
    t.add(*[InlineKeyboardButton("🎵 " + nome_musica(p), callback_data=f"mus:{i}")
            for i, p in enumerate(listar_musicas()[:40])])
    t.row(InlineKeyboardButton("🎲 Aleatória", callback_data="mus:rnd"),
          InlineKeyboardButton("↩️ Voltar", callback_data="voltar"))
    return t


def proximo(dia_semana: int, hora: int, minuto: int) -> datetime:
    d = agora().replace(hour=hora, minute=minuto, second=0, microsecond=0)
    d += timedelta(days=(dia_semana - d.weekday()) % 7)
    return d if d > agora() else d + timedelta(days=7)


def _teclado_agendar() -> InlineKeyboardMarkup:
    amanha = (agora() + timedelta(days=1)).replace(hour=7, minute=45, second=0, microsecond=0)
    opcoes = sorted({proximo(1, 7, 45), proximo(3, 7, 45), proximo(1, 12, 15), proximo(3, 12, 15), amanha})
    t = InlineKeyboardMarkup(row_width=2)
    t.add(*[InlineKeyboardButton(fmt_data(d), callback_data="ag:" + d.strftime("%Y%m%d%H%M")) for d in opcoes])
    t.row(InlineKeyboardButton("↩️ Voltar", callback_data="voltar"))
    return t


def _legenda() -> str:
    idx, item = rascunho["ideia"], banco["ideias"][rascunho["ideia"]]
    usada = " (já usada antes)" if item["usada"] else ""
    nota = "\n⚠️ Os números são exemplo: troque pelo caso real em ✏️ Editar texto." if item["tema"] in (
        "Bastidores", "Resultado do NOC") else ""
    est = rascunho["estilo"]
    visual = f"\n🎨 Visual: {ESTILOS[est]['nome']} ({est + 1}/{len(ESTILOS)})"
    if _eh_video():
        visual += f" · 🎵 {rascunho['arquivo'].get('musica', '')}"
    link = f"\n🔗 1º comentário: {rascunho['link']}" if rascunho["link"] else "\n🔗 Link no 1º comentário: /link URL"
    fim = "\n\n🔒 Envie a SENHA para publicar." if rascunho["fase"] == "senha" else ""
    return f"💡 Ideia nº {idx + 1} · {item['tema']}{usada}{visual}{link}\n\n{texto_rascunho()}{nota}{fim}"[:1024]


def _renderizar(chat_id: int, editar: bool):
    """Gera a imagem com o visual atual e mostra (editando a prévia existente quando possível)."""
    item = banco["ideias"][rascunho["ideia"]]
    png = gerar_imagem(item["texto"], rascunho["estilo"])
    trocar_arquivo({"bytes": png, "nome": "post.png", "tipo": "images"})
    rascunho["imagem_base"] = png
    teclado = _teclado_ideia(rascunho["fase"] == "senha")
    if editar and rascunho.get("msg"):
        try:
            bot.edit_message_media(InputMediaPhoto(png, caption=_legenda()), chat_id, rascunho["msg"],
                                   reply_markup=teclado)
            return
        except Exception as e:
            log.warning("Não consegui editar a prévia, enviando outra: %s", e)
    m = bot.send_photo(chat_id, io.BytesIO(png), caption=_legenda(), reply_markup=teclado)
    rascunho["msg"] = m.message_id


def mostrar_ideia(chat_id: int, idx: int | None, direto: bool, estilo: int | None = None, editar: bool = False):
    """Mostra a ideia com a imagem gerada. direto=True já pede a senha."""
    if idx is None:
        bot.send_message(chat_id, "O banco está vazio. Adicione com /novaideia Tema | texto")
        return
    msg = rascunho.get("msg") if editar else None
    link, agendar = (rascunho["link"], rascunho["agendar"]) if editar else ("", None)
    zerar()
    rascunho.update(
        fase="senha" if direto else "oferta",
        textos=[montar_post(banco["ideias"][idx])],
        ideia=idx,
        estilo=random.randrange(len(ESTILOS)) if estilo is None else estilo,
        msg=msg, link=link, agendar=agendar,
    )
    _renderizar(chat_id, editar)


def fazer_video(chat_id: int, musica: Path):
    """Transforma a imagem do rascunho em vídeo com a música escolhida."""
    if not rascunho.get("imagem_base"):
        bot.send_message(chat_id, "Não há imagem no rascunho para virar vídeo.")
        return
    aviso = bot.send_message(chat_id, f"🎬 Gerando vídeo com “{nome_musica(musica)}”… (uns segundos)")
    try:
        caminho = gerar_video(rascunho["imagem_base"], musica)
    except Exception as e:
        log.exception("Erro ao gerar vídeo")
        bot.edit_message_text(f"❌ Não consegui gerar o vídeo: {e}", chat_id, aviso.message_id)
        return
    trocar_arquivo({"caminho": caminho, "nome": "post.mp4", "tipo": "videos", "temp": True,
                    "musica": nome_musica(musica)})
    try:
        bot.delete_message(chat_id, aviso.message_id)
    except Exception:
        pass
    if rascunho["ideia"] is not None and rascunho["fase"] in ("oferta", "senha"):
        with open(caminho, "rb") as f:
            m = bot.send_video(chat_id, f, caption=_legenda(), supports_streaming=True,
                               reply_markup=_teclado_ideia(rascunho["fase"] == "senha"))
        rascunho["msg"] = m.message_id
    else:
        with open(caminho, "rb") as f:
            bot.send_video(chat_id, f, supports_streaming=True,
                           caption=f"🎬 Vídeo pronto com “{nome_musica(musica)}”.\n"
                                   "Mande /pronto para seguir, ou /musica para trocar a faixa.")


# ---------------------------------------------------------------- comandos
@bot.message_handler(commands=["meuid"])
def handle_meuid(message):
    bot.reply_to(message, f"Seu chat ID: {message.chat.id}")


@bot.message_handler(commands=["start", "ajuda", "help"])
def handle_start(message):
    bot.send_message(message.chat.id,
        "Postar:\n"
        "/postarideia – ideia pronta com imagem\n"
        "/postar – do zero (texto, imagem, PDF ou vídeo)\n"
        "/carrossel – várias imagens viram um PDF\n"
        "/pronto – terminar e ir para a senha\n"
        "/cancelar – descartar o rascunho\n\n"
        "No rascunho:\n"
        "/link URL – link no 1º comentário (/link github)\n"
        "/agendar ter 07:45 – agendar em vez de postar\n"
        "/musica – transformar a imagem em vídeo com música\n\n"
        "Agenda: /agendados · /desagendar N\n"
        "Ideias: /ideia · /ideias · /novaideia Tema | texto · /apagarideia N\n"
        "Outros: /rotina · /status")


@bot.message_handler(commands=["postar"])
def handle_postar(message):
    zerar()
    rascunho["fase"] = "coletando"
    bot.send_message(message.chat.id,
        "📝 Novo post. Envie agora:\n"
        "• o texto, e/ou\n"
        "• uma imagem, PDF ou vídeo (a legenda vira texto).\n\n"
        "Opcional: /link URL (1º comentário) · /musica (imagem vira vídeo)\n"
        "Quando terminar: /pronto (ou /agendar ter 07:45). Para desistir: /cancelar.")


@bot.message_handler(commands=["carrossel"])
def handle_carrossel(message):
    zerar()
    rascunho.update(fase="coletando", modo="carrossel")
    bot.send_message(message.chat.id,
        "📚 Carrossel em PDF. Envie:\n"
        "• as imagens NA ORDEM das páginas (pode mandar várias de uma vez);\n"
        "• o texto do post. A 1ª linha do texto vira o título do documento.\n\n"
        "Formato ideal das imagens: 1080×1350 (retrato) ou 1080×1080.\n"
        "Quando terminar: /pronto. Para desistir: /cancelar.")


@bot.message_handler(commands=["postarideia"])
def handle_postarideia(message):
    mostrar_ideia(message.chat.id, escolher_ideia(), direto=True)


@bot.message_handler(commands=["ideia"])
def handle_ideia(message):
    mostrar_ideia(message.chat.id, escolher_ideia(), direto=False)


@bot.message_handler(commands=["ideias"])
def handle_ideias(message):
    if not banco["ideias"]:
        bot.send_message(message.chat.id, "Banco vazio. Use /novaideia Tema | texto")
        return
    livres = sum(not i["usada"] for i in banco["ideias"])
    linhas = [f"📚 {len(banco['ideias'])} ideias, {livres} ainda não usadas (✅ = já postada)\n"]
    linhas += [f"{n}. {'✅ ' if i['usada'] else ''}[{i['tema']}] {i['texto']}" for n, i in enumerate(banco["ideias"], 1)]
    bloco = ""
    for linha in linhas:
        if len(bloco) + len(linha) > 3800:
            bot.send_message(message.chat.id, bloco)
            bloco = ""
        bloco += linha + "\n"
    bot.send_message(message.chat.id, bloco)


@bot.message_handler(commands=["novaideia"])
def handle_novaideia(message):
    resto = (message.text or "").split(maxsplit=1)
    resto = resto[1].strip() if len(resto) > 1 else ""
    if not resto:
        bot.send_message(message.chat.id,
            "Uso: /novaideia Tema | texto da ideia\n"
            "Ex.: /novaideia Técnico | Como identificar loop de rede em 5 minutos\n"
            "Temas com pergunta e hashtags prontas: Bastidores, Ferramenta, Técnico, Carreira, "
            "Liderança, Resultado do NOC, Pergunta, Frase.")
        return
    tema, texto = ("Geral", resto) if "|" not in resto else [p.strip() for p in resto.split("|", 1)]
    banco["ideias"].append({"tema": tema or "Geral", "texto": texto, "usada": False})
    salvar_banco()
    bot.send_message(message.chat.id, f"✅ Ideia nº {len(banco['ideias'])} adicionada em [{tema or 'Geral'}].")


@bot.message_handler(commands=["apagarideia"])
def handle_apagarideia(message):
    partes = (message.text or "").split()
    if len(partes) < 2 or not partes[1].isdigit() or not 1 <= int(partes[1]) <= len(banco["ideias"]):
        bot.send_message(message.chat.id, "Uso: /apagarideia N (veja o número em /ideias)")
        return
    item = banco["ideias"].pop(int(partes[1]) - 1)
    salvar_banco()
    zerar()  # os números mudaram; descarta prévia em aberto
    bot.send_message(message.chat.id, f"🗑️ Removida: {item['texto']}")


@bot.message_handler(commands=["cancelar"])
def handle_cancelar(message):
    zerar()
    bot.send_message(message.chat.id, "🗑️ Rascunho descartado.")


@bot.message_handler(commands=["link"])
def handle_link(message):
    if rascunho["fase"] is None:
        bot.send_message(message.chat.id, "Comece um post primeiro (/postar ou /postarideia) e depois use /link URL.")
        return
    partes = (message.text or "").split(maxsplit=1)
    valor = partes[1].strip() if len(partes) > 1 else ""
    if not valor or valor.lower() in ("remover", "nenhum", "tirar"):
        rascunho["link"] = ""
        bot.send_message(message.chat.id, "🔗 Sem link no 1º comentário. Para pôr um: /link https://...")
        return
    if valor.lower() == "github":
        if not GITHUB_URL:
            bot.send_message(message.chat.id, "Defina GITHUB_URL=https://github.com/seu-usuario no .env para usar /link github.")
            return
        valor = GITHUB_URL
    rascunho["link"] = valor
    bot.send_message(message.chat.id, f"🔗 Vou comentar isto logo após publicar:\n{valor}")


@bot.message_handler(commands=["musica"])
def handle_musica(message):
    arq = rascunho["arquivo"]
    if rascunho["fase"] is None or not (rascunho.get("imagem_base") or (arq and arq["tipo"] == "images")):
        bot.send_message(message.chat.id, "Primeiro monte um post com imagem (/postar + imagem, ou /ideia).")
        return
    if not listar_musicas():
        bot.send_message(message.chat.id, f"Nenhuma música na pasta {MUSICAS_DIR}. Veja musicas/LEIA-ME.txt.")
        return
    if not rascunho.get("imagem_base"):
        rascunho["imagem_base"] = ler_bytes(arq)
    m = bot.send_message(message.chat.id, "🎵 Escolha a música do vídeo:", reply_markup=_teclado_musicas())
    rascunho["msg"] = m.message_id


def preparar_para_senha(chat_id: int) -> bool:
    """Fecha o rascunho em coleta (monta o PDF do carrossel, mostra a prévia). False se não der."""
    if rascunho["modo"] == "carrossel" and rascunho["imagens"]:
        aviso = bot.send_message(chat_id, f"📚 Montando o PDF com {len(rascunho['imagens'])} páginas…")
        try:
            paginas = []
            for fid in rascunho["imagens"]:
                im = Image.open(io.BytesIO(bot.download_file(bot.get_file(fid).file_path))).convert("RGB")
                if im.width != 1080:
                    im = im.resize((1080, round(im.height * 1080 / im.width)))
                paginas.append(im)
            buf = io.BytesIO()
            paginas[0].save(buf, "PDF", save_all=True, append_images=paginas[1:], resolution=150)
        except Exception as e:
            log.exception("Erro ao montar PDF")
            bot.edit_message_text(f"❌ Não consegui montar o PDF: {e}", chat_id, aviso.message_id)
            return False
        texto = texto_rascunho()
        titulo = (texto.splitlines()[0] if texto else "Carrossel")[:80]
        nome = re.sub(r'[\\/:*?"<>|]', "", titulo) or "Carrossel"
        trocar_arquivo({"bytes": buf.getvalue(), "nome": f"{nome}.pdf", "tipo": "documents", "titulo": titulo})
        bot.delete_message(chat_id, aviso.message_id)
        bot.send_document(chat_id, io.BytesIO(buf.getvalue()), visible_file_name=f"{nome}.pdf",
                          caption=f"📚 Prévia do carrossel ({len(paginas)} páginas) · título: {titulo}")

    texto, arq = texto_rascunho(), rascunho["arquivo"]
    if not texto and not arq:
        bot.send_message(chat_id, "O rascunho está vazio. Envie o texto e/ou o anexo antes.")
        return False
    rascunho["fase"] = "senha"
    previa = texto if len(texto) <= 1500 else texto[:1500] + "…"
    if arq and "bytes" in arq and arq["tipo"] == "images":
        bot.send_photo(chat_id, io.BytesIO(arq["bytes"]), caption=f"👀 Prévia:\n\n{previa}"[:1024])
    else:
        tipo = {"images": "imagem", "documents": "documento", "videos": "vídeo"}.get(arq["tipo"], "") if arq else ""
        anexo = f"📎 Anexo ({tipo}): {arq['nome']}" if arq else "📎 Sem anexo"
        bot.send_message(chat_id, f"👀 Prévia do post:\n\n{previa or '(sem texto)'}\n\n{anexo}")
    return True


@bot.message_handler(commands=["pronto"])
def handle_pronto(message):
    if rascunho["fase"] != "coletando":
        bot.send_message(message.chat.id, "Nenhum post em andamento. Comece com /postar, /postarideia ou /carrossel.")
        return
    if preparar_para_senha(message.chat.id):
        bot.send_message(message.chat.id, pedido_de_senha())


def interpretar_quando(texto: str) -> datetime | None:
    """Aceita: 'ter 07:45', 'amanhã 8h', 'hoje 18:30', '12/12 9h', '07:45'."""
    t = texto.lower().replace("á", "a").replace("ã", "a")
    m = re.search(r"(\d{1,2})\s*[:h]\s*(\d{2})?", t)
    if not m:
        return None
    hora, minuto = int(m.group(1)), int(m.group(2) or 0)
    if hora > 23 or minuto > 59:
        return None
    base = agora().replace(hour=hora, minute=minuto, second=0, microsecond=0)
    resto = t[:m.start()] + t[m.end():]
    dias = {"seg": 0, "ter": 1, "qua": 2, "qui": 3, "sex": 4, "sab": 5, "dom": 6}
    data = re.search(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", resto)
    if data:
        ano = int(data.group(3)) if data.group(3) else base.year
        ano += 2000 if ano < 100 else 0
        try:
            d = base.replace(year=ano, month=int(data.group(2)), day=int(data.group(1)))
        except ValueError:
            return None
        if not data.group(3) and d < agora():
            d = d.replace(year=d.year + 1)
        return d
    if "amanha" in resto:
        return base + timedelta(days=1)
    if "hoje" in resto:
        return base
    for nome, wd in dias.items():
        if nome in resto:
            d = base + timedelta(days=(wd - base.weekday()) % 7)
            return d if d > agora() else d + timedelta(days=7)
    return base if base > agora() else base + timedelta(days=1)


@bot.message_handler(commands=["agendar"])
def handle_agendar(message):
    if rascunho["fase"] not in ("coletando", "oferta", "senha"):
        bot.send_message(message.chat.id, "Monte o post primeiro (/postar, /postarideia ou /carrossel) e depois use /agendar.")
        return
    partes = (message.text or "").split(maxsplit=1)
    quando = interpretar_quando(partes[1]) if len(partes) > 1 else None
    if not quando:
        bot.send_message(message.chat.id, "Uso: /agendar ter 07:45 · /agendar amanhã 8h · /agendar 12/12 9:30 · /agendar hoje 18h")
        return
    if quando <= agora():
        bot.send_message(message.chat.id, "Esse horário já passou. Escolha um horário no futuro.")
        return
    if rascunho["fase"] == "coletando" and not preparar_para_senha(message.chat.id):
        return
    rascunho.update(fase="senha", agendar=quando.isoformat())
    bot.send_message(message.chat.id, pedido_de_senha())


@bot.message_handler(commands=["agendados"])
def handle_agendados(message):
    if not agenda:
        bot.send_message(message.chat.id, "Nenhum post agendado. Monte um post e use /agendar ter 07:45.")
        return
    linhas = ["⏰ Posts agendados:\n"]
    for n, item in enumerate(sorted_agenda(), 1):
        anexo = {"images": "🖼️", "documents": "📚", "videos": "🎬"}.get((item.get("arquivo") or {}).get("tipo"), "📝")
        resumo = item["texto"].replace("\n", " ")[:70]
        linhas.append(f"{n}. {fmt_data(datetime.fromisoformat(item['quando']))} {anexo} {resumo}")
    linhas.append("\nCancelar: /desagendar N")
    bot.send_message(message.chat.id, "\n".join(linhas))


@bot.message_handler(commands=["desagendar"])
def handle_desagendar(message):
    partes = (message.text or "").split()
    lista = sorted_agenda()
    if len(partes) < 2 or not partes[1].isdigit() or not 1 <= int(partes[1]) <= len(lista):
        bot.send_message(message.chat.id, "Uso: /desagendar N (veja o número em /agendados)")
        return
    item = lista[int(partes[1]) - 1]
    remover_agendado(item)
    bot.send_message(message.chat.id, f"🗑️ Agendamento de {fmt_data(datetime.fromisoformat(item['quando']))} cancelado.")


@bot.message_handler(commands=["status"])
def handle_status(message):
    try:
        r = requests.get("https://api.linkedin.com/v2/userinfo",
                         headers={"Authorization": f"Bearer {LINKEDIN_TOKEN}"}, timeout=20)
        if r.ok:
            dados = r.json()
            ok_urn = PERSON_URN.endswith(dados.get("sub", "?"))
            vence = validade_token()
            if vence:
                dias = (vence.date() - agora().date()).days
                validade = f"Vence em {vence:%d/%m/%Y} ({dias} dias)"
            else:
                validade = "Validade desconhecida: ponha LINKEDIN_TOKEN_EXPIRA (ou CLIENT_ID/SECRET) no .env"
            bot.send_message(message.chat.id,
                f"✅ Token válido: {dados.get('name', '?')}\n"
                f"PERSON_URN {'confere' if ok_urn else 'NÃO confere com o token!'}\n"
                f"📅 {validade}\n"
                f"⏰ Agendados: {len(agenda)} · 🎵 Músicas: {len(listar_musicas())}")
        else:
            bot.send_message(message.chat.id,
                f"❌ Token recusado ({r.status_code}). Rode o obter_token.py e atualize o .env.")
    except Exception as e:
        bot.send_message(message.chat.id, f"❌ Não consegui falar com o LinkedIn: {e}")


@bot.message_handler(commands=["rotina"])
def handle_rotina(message):
    bot.send_message(message.chat.id, plano_da_semana(agora()))


# ---------------------------------------------------------------- botões
@bot.callback_query_handler(func=lambda c: True)
def handle_botao(call):
    if call.message.chat.id != MEU_CHAT_ID:
        bot.answer_callback_query(call.id)
        return
    chat, msg_id, dado = call.message.chat.id, call.message.message_id, call.data
    bot.answer_callback_query(call.id)

    def tirar_botoes():
        try:
            bot.edit_message_reply_markup(chat, msg_id, reply_markup=None)
        except Exception:
            pass

    if rascunho["fase"] not in ("oferta", "senha", "coletando") or rascunho.get("msg") != msg_id:
        tirar_botoes()
        bot.send_message(chat, "Essa prévia já expirou. Use /ideia ou /postarideia.")
        return

    eh_ideia = rascunho["ideia"] is not None
    direto = rascunho["fase"] == "senha"
    voltar = _teclado_ideia(direto) if eh_ideia else None

    if dado == "voltar":
        if voltar:
            bot.edit_message_reply_markup(chat, msg_id, reply_markup=voltar)
        else:
            tirar_botoes()
    elif dado.startswith("mus:"):
        musicas = listar_musicas()
        if not musicas:
            bot.send_message(chat, "A pasta de músicas está vazia. Veja musicas/LEIA-ME.txt.")
            return
        escolha = random.choice(musicas) if dado == "mus:rnd" else musicas[int(dado[4:]) % len(musicas)]
        tirar_botoes()
        fazer_video(chat, escolha)
    elif not eh_ideia:
        tirar_botoes()
    elif dado == "visual":
        rascunho["estilo"] = (rascunho["estilo"] + 1) % len(ESTILOS)
        _renderizar(chat, editar=True)
    elif dado == "visuais":
        bot.edit_message_reply_markup(chat, msg_id, reply_markup=_teclado_visuais())
    elif dado.startswith("est:"):
        escolha = dado[4:]
        rascunho["estilo"] = random.randrange(len(ESTILOS)) if escolha == "rnd" else int(escolha) % len(ESTILOS)
        _renderizar(chat, editar=True)
    elif dado == "outra":
        mostrar_ideia(chat, escolher_ideia(excluir=rascunho["ideia"]), direto=direto,
                      estilo=rascunho["estilo"], editar=True)
    elif dado == "video":
        if not listar_musicas():
            bot.send_message(chat, f"Nenhuma música na pasta {MUSICAS_DIR}. Veja musicas/LEIA-ME.txt.")
            return
        bot.edit_message_reply_markup(chat, msg_id, reply_markup=_teclado_musicas())
    elif dado == "imagem":
        tirar_botoes()
        _renderizar(chat, editar=False)
    elif dado == "agendar":
        bot.edit_message_reply_markup(chat, msg_id, reply_markup=_teclado_agendar())
    elif dado.startswith("ag:"):
        tirar_botoes()
        quando = datetime.strptime(dado[3:], "%Y%m%d%H%M").replace(tzinfo=BRASILIA)
        rascunho.update(fase="senha", agendar=quando.isoformat())
        bot.send_message(chat, pedido_de_senha() + "\n(Outro horário: /agendar qui 12:15)")
    elif dado == "postar":
        tirar_botoes()
        rascunho.update(fase="senha", agendar=None)
        bot.send_message(chat, pedido_de_senha())
    elif dado == "editar":
        tirar_botoes()
        rascunho.update(fase="coletando", textos=[])
        bot.send_message(chat, "✏️ Envie o novo texto do post (o anexo foi mantido; mande outro se quiser trocar). "
                               "Depois, /pronto.")
    elif dado == "cancelar":
        tirar_botoes()
        zerar()
        bot.send_message(chat, "🗑️ Rascunho descartado.")


# ---------------------------------------------------------------- conteúdo
def _avisar_paginas(chat_id: int):
    n = len(rascunho["imagens"])
    falta = "Envie o texto (a 1ª linha vira título) ou /pronto." if not texto_rascunho() else "Mande /pronto quando terminar."
    bot.send_message(chat_id, f"🖼️ {n} página(s) no carrossel. {falta}")


@bot.message_handler(content_types=["text", "photo", "document", "video"])
def handle_conteudo(message):
    fase = rascunho["fase"]

    if fase == "senha":
        if message.content_type != "text":
            bot.send_message(message.chat.id, "Estou esperando a senha. Envie a senha ou /cancelar.")
            return
        if message.text.startswith("/"):
            bot.send_message(message.chat.id, "Comando desconhecido. Envie a senha, ou /cancelar.")
            return
        apagar(message)
        ok, erro = checar_senha(message.text.strip())
        if not ok:
            bot.send_message(message.chat.id, erro)
            return
        if rascunho["agendar"]:
            salvar_agendamento(message.chat.id)
        else:
            enviar_post(message.chat.id)
        return

    if fase == "oferta":
        bot.send_message(message.chat.id, "Use os botões da ideia acima, ou /postar para um post do zero.")
        return

    if fase != "coletando":
        bot.send_message(message.chat.id, "Para criar um post: /postarideia (pronto), /postar (do zero) ou /carrossel.")
        return

    if message.content_type == "text":
        if message.text.startswith("/"):
            bot.send_message(message.chat.id, "Comando desconhecido. Veja /ajuda.")
            return
        rascunho["textos"].append(message.text.strip())
        aviso = "Envie um anexo se quiser, ou /pronto." if not (rascunho["arquivo"] or rascunho["imagens"]) else "Mande /pronto quando terminar."
        bot.send_message(message.chat.id, f"✍️ Texto recebido ({len(texto_rascunho())} caracteres). {aviso}")
        return

    anexo, erro = anexo_da_mensagem(message)
    if erro:
        bot.send_message(message.chat.id, erro)
        return
    if message.caption:
        rascunho["textos"].append(message.caption.strip())

    if rascunho["modo"] == "carrossel" and anexo["tipo"] == "images":
        rascunho["imagens"].append(anexo["file_id"])
        # várias fotos chegam juntas: responde uma vez só, quando pararem de chegar
        if rascunho["_timer"]:
            rascunho["_timer"].cancel()
        rascunho["_timer"] = threading.Timer(2.0, _avisar_paginas, args=(message.chat.id,))
        rascunho["_timer"].start()
        return

    trocou = rascunho["arquivo"] is not None
    trocar_arquivo(anexo)
    rascunho["imagem_base"] = None
    msg = "📎 Anexo recebido" + (" (substituí o anterior: 1 anexo por post)" if trocou else "") + "."
    if anexo["tipo"] == "images":
        msg += " Quer virar vídeo com música? /musica."
    msg += " Mande /pronto quando terminar." if texto_rascunho() else " Envie o texto ou /pronto."
    bot.send_message(message.chat.id, msg)


def publicar_conteudo(texto: str, arq: dict | None, link: str) -> tuple[str, str]:
    """Faz upload do anexo, publica e comenta o link. Retorna (link do post, aviso sobre o comentário)."""
    caminho_tmp = None
    try:
        asset, titulo = None, ""
        if arq:
            if "caminho" in arq:
                caminho = arq["caminho"]
            else:
                fd, caminho_tmp = tempfile.mkstemp(suffix=os.path.splitext(arq["nome"])[1] or ".bin")
                with os.fdopen(fd, "wb") as f:
                    f.write(ler_bytes(arq))
                caminho = caminho_tmp
            asset = upload_arquivo(caminho, arq["tipo"])
            if arq["tipo"] == "documents":
                titulo = arq.get("titulo") or os.path.splitext(arq["nome"])[0]
        url, post_urn = publicar(texto, asset, titulo)
    finally:
        if caminho_tmp and os.path.exists(caminho_tmp):
            os.remove(caminho_tmp)
    aviso = ""
    if link and post_urn:
        try:
            comentar(post_urn, link)
            aviso = "\n🔗 Link comentado."
        except Exception as e:
            log.exception("Erro ao comentar")
            aviso = f"\n⚠️ Publicou, mas não consegui comentar o link: {e}"
    return url, aviso


def registrar_publicacao(ideia_texto: str | None):
    if ideia_texto:
        for item in banco["ideias"]:
            if item["texto"] == ideia_texto:
                item["usada"] = True
    banco["ultimo_post"] = agora().date().isoformat()
    salvar_banco()


def enviar_post(chat_id: int):
    aviso = bot.send_message(chat_id, "⏳ Publicando no LinkedIn..." + (" (vídeo pode levar 1–2 min)" if _eh_video() else ""))
    try:
        url, extra = publicar_conteudo(texto_rascunho(), rascunho["arquivo"], rascunho["link"])
        idx = rascunho["ideia"]
        registrar_publicacao(banco["ideias"][idx]["texto"] if idx is not None and idx < len(banco["ideias"]) else None)
        zerar()
        bot.edit_message_text(f"✅ POSTADO!\n{url}{extra}", chat_id, aviso.message_id)
        lembrar_comentarios(chat_id)
    except Exception as e:
        log.exception("Erro ao publicar")
        rascunho["fase"] = "senha"  # mantém o rascunho para tentar de novo
        bot.edit_message_text(
            f"❌ Não publicou: {e}\n\nO rascunho foi mantido: envie a senha de novo para tentar, ou /cancelar.",
            chat_id, aviso.message_id)


# ---------------------------------------------------------------- agenda
_lock_agenda = threading.Lock()


def carregar_agenda() -> list:
    if AGENDA_ARQ.exists():
        try:
            return json.loads(AGENDA_ARQ.read_text(encoding="utf-8"))
        except Exception:
            log.exception("agendados.json inválido")
    return []


agenda = carregar_agenda()


def salvar_agenda():
    with _lock_agenda:
        AGENDA_ARQ.write_text(json.dumps(agenda, ensure_ascii=False, indent=2), encoding="utf-8")


def sorted_agenda() -> list:
    return sorted(agenda, key=lambda i: i["quando"])


def remover_agendado(item: dict):
    arq = item.get("arquivo")
    if arq and os.path.exists(arq["caminho"]):
        try:
            os.remove(arq["caminho"])
        except OSError:
            pass
    if item in agenda:
        agenda.remove(item)
    salvar_agenda()


def salvar_agendamento(chat_id: int):
    """Grava o rascunho (com o anexo em disco) para publicar depois."""
    try:
        arq_salvo = None
        arq = rascunho["arquivo"]
        ident = uuid.uuid4().hex[:10]
        if arq:
            AGENDA_DIR.mkdir(exist_ok=True)
            destino = AGENDA_DIR / f"{ident}{os.path.splitext(arq['nome'])[1] or '.bin'}"
            destino.write_bytes(ler_bytes(arq))
            arq_salvo = {"caminho": str(destino), "nome": arq["nome"], "tipo": arq["tipo"], "titulo": arq.get("titulo", "")}
        idx = rascunho["ideia"]
        item = {
            "id": ident,
            "quando": rascunho["agendar"],
            "texto": texto_rascunho(),
            "link": rascunho["link"],
            "arquivo": arq_salvo,
            "ideia_texto": banco["ideias"][idx]["texto"] if idx is not None and idx < len(banco["ideias"]) else None,
            "tentativas": 0,
        }
        agenda.append(item)
        salvar_agenda()
        quando = datetime.fromisoformat(item["quando"])
        zerar()
        bot.send_message(chat_id, f"⏰ AGENDADO para {fmt_data(quando)}.\nVer: /agendados · cancelar: /desagendar N\n"
                                  "(O bot precisa estar ligado nesse horário.)")
    except Exception as e:
        log.exception("Erro ao agendar")
        bot.send_message(chat_id, f"❌ Não consegui agendar: {e}")


def publicar_agendados():
    for item in sorted_agenda():
        quando = datetime.fromisoformat(item["quando"])
        if quando > agora() or item.get("proxima", "") > agora().isoformat():
            continue
        atraso = (agora() - quando).total_seconds() > 15 * 60
        try:
            url, extra = publicar_conteudo(item["texto"], item.get("arquivo"), item.get("link", ""))
            registrar_publicacao(item.get("ideia_texto"))
            remover_agendado(item)
            nota = " (atrasado: o bot estava desligado no horário)" if atraso else ""
            bot.send_message(MEU_CHAT_ID, f"✅ POSTADO (agendado){nota}!\n{url}{extra}")
            lembrar_comentarios(MEU_CHAT_ID)
        except Exception as e:
            log.exception("Erro ao publicar agendado")
            item["tentativas"] = item.get("tentativas", 0) + 1
            if item["tentativas"] >= 3:
                remover_agendado(item)
                bot.send_message(MEU_CHAT_ID, f"❌ Desisti do post agendado para {fmt_data(quando)} depois de 3 tentativas: {e}")
            else:
                item["proxima"] = (agora() + timedelta(minutes=5)).isoformat()
                salvar_agenda()
                bot.send_message(MEU_CHAT_ID, f"⚠️ Falhou o post agendado ({e}). Tento de novo em 5 min.")


# ---------------------------------------------------------------- rotina (da página Rotina LinkedIn)
MESES = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
ESPECIAIS = [
    "Resultado do NOC no mês: SLA, tempo médio de reparo, rompimentos atendidos e uma lição (só números públicos ou percentuais).",
    "Carrossel técnico em PDF (/carrossel): 5 a 8 páginas ensinando algo (OSPF no MikroTik, sinal de ONU, VLAN em FTTH, painel de SLA).",
    "Um pedaço da carreira: do estoque ao NOC, o primeiro script, o primeiro time que liderou.",
    "Opinião ou pergunta para a rede. Ex.: “qual o maior vilão do SLA no seu provedor?”",
]
TEMAS_TERCA = ["Bastidores", "Resultado do NOC"]
TEMAS_QUINTA_IMPAR = ["Ferramenta", "Técnico"]
TEMAS_QUINTA_PAR = ["Liderança", "Carreira"]


def semana_do_mes(d: datetime) -> int:
    return min((d.day - 1) // 7 + 1, 4)


def temas_quinta(d: datetime) -> list[str]:
    return TEMAS_QUINTA_IMPAR if d.isocalendar()[1] % 2 else TEMAS_QUINTA_PAR


def post_de_quinta(d: datetime) -> str:
    if d.isocalendar()[1] % 2:
        return "um projeto do GitHub ou dica técnica (/link github no 1º comentário)"
    return "uma prática de liderança ou um pedaço da carreira"


def sugestao(temas) -> str:
    idx = escolher_ideia(temas, aleatoria=False)
    return f"nº {idx + 1} · {banco['ideias'][idx]['texto']}" if idx is not None else "(banco vazio)"


def plano_da_semana(d: datetime) -> str:
    seg = d - timedelta(days=d.weekday())
    qui = seg + timedelta(days=3)
    prox = [i for i in sorted_agenda() if datetime.fromisoformat(i["quando"]) >= seg]
    agendados = "\n".join(f"   ⏰ {fmt_data(datetime.fromisoformat(i['quando']))}: {i['texto'][:50]}" for i in prox[:5])
    return (
        f"📅 Semana {d.isocalendar()[1]} · {semana_do_mes(d)}ª semana de {MESES[d.month - 1]}\n\n"
        f"Terça: post de bastidores do NOC (7h30–9h ou 12h–13h)\n"
        f"   💡 {sugestao(TEMAS_TERCA)}\n"
        f"Quinta: {post_de_quinta(qui)}\n"
        f"   💡 {sugestao(temas_quinta(qui))}\n"
        f"Post especial da semana: {ESPECIAIS[semana_do_mes(d) - 1]}\n\n"
        f"Já agendados:\n{agendados or '   (nenhum: use /ideia e o botão ⏰ Agendar)'}\n\n"
        f"Todo dia útil: comentar 3 posts da área (15 min).\n"
        f"Depois de cada post: responder os comentários na primeira hora."
    )


def ultimo_domingo(d: datetime) -> bool:
    return d.weekday() == 6 and d.day + 7 > monthrange(d.year, d.month)[1]


def lembretes_de_hoje(d: datetime) -> list[tuple]:
    """(id, 'HH:MM', texto, temas_para_mostrar_ideia_ou_None). Ajuste os horários aqui."""
    itens = []
    wd = d.weekday()  # 0 = segunda
    hoje = d.date().isoformat()
    postou_hoje = banco.get("ultimo_post") == hoje
    agendado_hoje = any(i["quando"][:10] == hoje for i in agenda)
    if wd == 6:
        itens.append(("dom", "18:00",
            "☕ Domingo: hora de preparar e AGENDAR os 2 posts da semana (/ideia → ⏰ Agendar).\n\n"
            + plano_da_semana(d + timedelta(days=1)), None))
    if ultimo_domingo(d):
        itens.append(("rev", "19:00",
            "🧾 Revisão do mês:\n• Atualizar título e Sobre se algo mudou\n"
            "• Pôr os 3 melhores posts em Destaques\n• Anotar os números do mês (Analytics)\n"
            "• Ver qual tema rendeu mais\n• Atualizar o GitHub\n• Escolher os 4 posts especiais do próximo mês\n"
            "• Adicionar ideias novas com /novaideia", None))
    if wd < 5:
        itens.append(("int", "12:00", "💬 15 minutos: comente 3 posts da área com conteúdo (“aqui no NOC a gente resolveu assim…”).", None))
    if wd in (1, 3) and not postou_hoje and not agendado_hoje:
        temas = TEMAS_TERCA if wd == 1 else temas_quinta(d)
        titulo = "post de bastidores do NOC" if wd == 1 else post_de_quinta(d)
        itens.append(("dia", "07:30", f"📣 Hoje é dia de {titulo}! Sugestão abaixo 👇 (ou /postar para escrever do zero)", temas))
        itens.append(("cobra", "18:00", "⏰ O post de hoje ainda não saiu. Que tal agora? /postarideia ou /postar", None))
    itens.append(("token", "09:00", None, None))  # checagem diária do token (só avisa se estiver perto de vencer)
    return itens


def checar_token():
    vence = validade_token()
    if not vence:
        return
    dias = (vence.date() - agora().date()).days
    if dias < 0:
        bot.send_message(MEU_CHAT_ID, "🚨 O token do LinkedIn VENCEU. Rode python obter_token.py, atualize o .env e reinicie o bot.")
    elif dias <= 7:
        bot.send_message(MEU_CHAT_ID,
            f"⚠️ O token do LinkedIn vence em {dias} dia(s) ({vence:%d/%m}).\n"
            "Rode python obter_token.py, cole LINKEDIN_TOKEN e LINKEDIN_TOKEN_EXPIRA no .env e reinicie o bot.")


_enviados: set[str] = set()


def lembrar_comentarios(chat_id: int):
    def aviso():
        try:
            bot.send_message(chat_id, "⏰ Seu post está no ar há 30 min: responda os comentários agora, "
                                      "é a primeira hora que decide o alcance.")
        except Exception:
            log.exception("Falha no lembrete de comentários")
    t = threading.Timer(30 * 60, aviso)
    t.daemon = True
    t.start()


def loop_fundo():
    """A cada 30 s: publica agendados vencidos e manda os lembretes do dia."""
    time.sleep(5)
    try:
        checar_token()  # uma vez ao ligar
    except Exception:
        log.exception("Erro ao checar token")
    while True:
        try:
            publicar_agendados()
        except Exception:
            log.exception("Erro na agenda")
        try:
            d = agora()
            for ident, hora, texto, temas in lembretes_de_hoje(d):
                h, m = map(int, hora.split(":"))
                alvo = d.replace(hour=h, minute=m, second=0, microsecond=0)
                chave = f"{d.date()}-{ident}"
                # janela de 10 min: se o bot ligar depois disso, não manda lembrete velho
                if chave in _enviados or not (alvo <= d < alvo + timedelta(minutes=10)):
                    continue
                _enviados.add(chave)
                if ident == "token":
                    checar_token()
                    continue
                if not LEMBRETES_ATIVOS:
                    continue
                bot.send_message(MEU_CHAT_ID, texto)
                # só mostra a ideia se não houver um post sendo montado
                if temas and rascunho["fase"] in (None, "oferta"):
                    mostrar_ideia(MEU_CHAT_ID, escolher_ideia(temas, aleatoria=False), direto=False)
        except Exception:
            log.exception("Erro no loop de lembretes")
        time.sleep(30)


if __name__ == "__main__":
    if MEU_CHAT_ID == 0:
        log.warning("MEU_CHAT_ID não definido: mande /meuid para o bot e coloque o número no .env.")
    else:
        try:
            bot.set_my_commands([
                BotCommand("postarideia", "Postar uma ideia pronta com imagem"),
                BotCommand("postar", "Post do zero (texto, imagem, PDF ou vídeo)"),
                BotCommand("carrossel", "Várias imagens viram um PDF"),
                BotCommand("pronto", "Terminar e informar a senha"),
                BotCommand("agendar", "Agendar o rascunho: /agendar ter 07:45"),
                BotCommand("link", "Link no 1º comentário: /link URL"),
                BotCommand("musica", "Imagem vira vídeo com música"),
                BotCommand("cancelar", "Descartar o rascunho"),
                BotCommand("agendados", "Ver posts agendados"),
                BotCommand("ideia", "Sugestão com prévia da imagem"),
                BotCommand("ideias", "Ver o banco de ideias"),
                BotCommand("novaideia", "Adicionar ideia: Tema | texto"),
                BotCommand("rotina", "Plano da semana"),
                BotCommand("status", "Token, agenda e músicas"),
            ])
        except Exception as e:
            log.warning("Não consegui registrar o menu de comandos: %s", e)
        threading.Thread(target=loop_fundo, daemon=True).start()
        log.info("Agenda ativa%s (horário de Brasília). %d post(s) agendado(s).",
                 " e lembretes" if LEMBRETES_ATIVOS else "", len(agenda))
    log.info("Bot rodando...")
    bot.infinity_polling(skip_pending=True)
