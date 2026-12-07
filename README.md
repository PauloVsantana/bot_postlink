# bot_postlink
Bot para postar no linkedin via telegram
# 🤖 Bot de Publicação no LinkedIn via Telegram

Bot pessoal em Python para criar, agendar e publicar conteúdos no **LinkedIn** diretamente pelo **Telegram**, com geração automática de artes (`1080x1080`), conversão de imagens em vídeos com música, criação de carrosséis em PDF e lembretes de rotina de postagem.

---

## ✨ Funcionalidades

- **Publicação direta (`/postar`)**: Envie texto, imagem, documento (`.pdf`, `.doc`, `.docx`, `.ppt`, `.pptx`) ou vídeo (`.mp4`, `.mov`).
- **Carrossel automático (`/carrossel`)**: Envie uma sequência de imagens e o bot gera automaticamente um arquivo PDF multipágina pronto para publicação como documento no LinkedIn (usando a primeira linha do texto como título).
- **Banco de ideias com geração de arte (`/ideia` e `/postarideia`)**:
  - Banco integrado (`banco.json`) com ideias categorizadas (*Bastidores*, *Ferramenta*, *Técnico*, *Carreira*, *Liderança*, *Resultado do NOC*, *Pergunta*, *Frase*), perguntas de engajamento e hashtags automáticas.
  - Renderização de cartões `1080x1080` via **Pillow** com **16 estilos visuais** (degradês, temas neon/synthwave, ondas e grafos de rede).
- **Imagem para Vídeo com Música (`/musica`)**: Converte imagens estáticas em vídeos MP4 (`1080x1080`, 30 fps) com efeito *zoom-in* suave e trilha sonora da pasta `musicas/` via **FFmpeg**.
- **Link no 1º comentário (`/link`)**: Publica a URL como primeiro comentário logo após o post ir ao ar (inclui atalho `/link github` usando a variável `GITHUB_URL`).
- **Agendamento (`/agendar`)**: Suporta datas e horários em linguagem natural (ex.: `ter 07:45`, `amanhã 8h`, `12/12 9:30`) com fila persistente em `agendados.json`.
- **Rotina e Lembretes Automáticos (`/rotina`)**:
  - Planejamento semanal (terças e quintas), lembretes de domingo para agendar a semana, revisão mensal no último domingo do mês e aviso diário para comentar posts da área.
  - Alerta 30 minutos após cada postagem para responder comentários na primeira hora.
  - Monitoramento preventivo da data de expiração do token do LinkedIn.
- **Segurança**:
  - Responde exclusivamente ao `MEU_CHAT_ID` configurado (ignora qualquer outro usuário).
  - Exige senha (`SENHA_POST`) com comparação segura (`hmac.compare_digest`), apaga automaticamente a mensagem da senha no chat e aplica bloqueio temporário de 15 minutos após 5 tentativas incorretas.

---

## 🛠️ Tecnologias Utilizadas

- **Python 3.10+**
- [pyTelegramBotAPI (`telebot`)](https://github.com/eternnoir/pyTelegramBotAPI) — Interface com a API de Bots do Telegram
- [Requests](https://requests.readthedocs.io/) — Integração direta com a API REST do LinkedIn (`/rest/posts`, `/rest/images`, `/rest/documents`, `/rest/videos`, `/rest/socialActions`)
- [Pillow (PIL)](https://python-pillow.org/) — Geração de imagens e compilação de carrosséis em PDF
- [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) — Processamento de vídeo com zoom e áudio
- [python-dotenv](https://github.com/theskumar/python-dotenv) — Gerenciamento de variáveis de ambiente

---

## 📋 Pré-requisitos

1. **Token de Bot do Telegram** criado via [@BotFather](https://t.me/BotFather).
2. **Aplicativo no [LinkedIn Developers](https://www.linkedin.com/developers/)** com acesso à API de compartilhamento (*Share on LinkedIn* / *OpenID Connect*) para obter o `LINKEDIN_TOKEN` e o `PERSON_URN` (`urn:li:person:XXXX`).
3. **Python 3.10 ou superior** instalado.

---

## 🚀 Instalação e Configuração

### 1. Clone o repositório e instale as dependências

```bash
git clone [https://github.com/seu-usuario/seu-repositorio.git](https://github.com/seu-usuario/seu-repositorio.git)
cd seu-repositorio
python -m venv venv
source venv/bin/activate  # No Windows: venv\Scripts\activate
pip install pyTelegramBotAPI requests pillow python-dotenv imageio-ffmpeg
