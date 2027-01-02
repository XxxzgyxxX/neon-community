# ZGY VOZ — bot de call da ZGY HUB 🎙️

Esse é o **segundo bot** do servidor, **só de música na call**: entra na
call e toca música. Ele **não escuta, não transcreve, não conversa e não
fala texto** (essas funções foram removidas a pedido do ZGY em 2026-12-31)
e **não precisa de `OPENAI_API_KEY`** — se essa variável existir no
Railway, pode apagar. O bot principal (texto, `!limpar` etc.) continua
como está — esse aqui é separado e **não tem permissão de apagar nada**.

**Bot privado:** ele só fica no servidor **ZGY HUB - COMMUNITY**. Se
alguém tentar adicionar em outro servidor, ele sai na hora sozinho
(`on_guild_join` + varredura no `on_ready`), e os comandos já eram
travados só nessa guild. Pra fechar de vez, no Developer Portal →
**Bot** → desliga **Public Bot** (aí só o dono consegue adicionar).

Segue os passos na ordem. Dá pra fazer quase tudo pelo celular.

---

## Passo 1 — Criar o bot no Discord (5 min)

1. Abre **discord.com/developers/applications** no navegador e entra com tua conta.
2. Aperta **New Application**, nome: **ZGY VOZ**. Confirma.
3. No menu da esquerda, entra em **Bot**.
4. Aperta **Reset Token** → **Yes, do it!** → copia o token que aparecer.
   - ⚠️ **Esse token é a senha do bot.** Não manda pra ninguém, nem no chat,
     nem em print. Tu vai colar ele só lá no Railway (Passo 3).
5. Ainda na página **Bot**, desce até **Privileged Gateway Intents** e liga:
   - **Message Content Intent** (pra ele enxergar os comandos)
   - Salva (**Save Changes**).
6. Volta em **General Information** e copia o **Application ID** (um número
   comprido). Tu vai usar no próximo passo.

## Passo 2 — Colocar o bot no servidor

Monta este link trocando `SEU_APPLICATION_ID` pelo número que tu copiou:

```
https://discord.com/oauth2/authorize?client_id=SEU_APPLICATION_ID&scope=bot+applications.commands&permissions=36703232
```

> O `applications.commands` é o que libera os **comandos de barra** (`/call`,
> `/tocar` etc.). Se o bot já estava no servidor sem esse scope, abre o link
> de novo e readiciona por cima — não perde nada, só libera a barra.

Abre o link, escolhe o servidor **ZGY HUB - COMMUNITY** e autoriza.

Essas permissões (36703232) são só as mínimas de voz:
ver canais, enviar mensagens, **conectar**, **falar** e usar atividade de voz.
**Nada de administrador, nada de apagar mensagens.** É de propósito, por segurança.

## Passo 3 — Hospedar no Railway (ele fica online 24h)

1. Cria conta em **railway.app** (dá pra entrar com GitHub).
2. Sobe estes arquivos pra um repositório no teu GitHub
   (`voice_bot.py`, `requirements.txt`, `Procfile`, `nixpacks.toml`,
   `railway.json`, `.gitignore`).
   - ⚠️ **NÃO sobe o token** nem arquivo `.env` pro GitHub. O `.gitignore`
     já protege isso.
3. No Railway: **New Project → Deploy from GitHub repo** → escolhe o repositório.
4. Abre o serviço criado → aba **Variables** → **New Variable**:
   - Nome: `DISCORD_TOKEN`
   - Valor: cola o token do Passo 1 (só o token, sem a palavra "Bot" na frente)
5. O Railway instala tudo sozinho (o `nixpacks.toml` já pede Python + ffmpeg)
   e liga o bot. Na aba **Deployments → View Logs** deve aparecer:
   `ZGY VOZ online como ZGY VOZ#...`
6. Pronto! Vai no Discord e testa: entra numa call e manda `!call` no chat.

> O plano gratuito do Railway tem limite de horas por mês. Se acabar, o bot
> dorme até o mês virar ou tu assinar o plano pago. Alternativa grátis:
> rodar no teu PC (Passo 4).

## Passo 4 — Alternativa: rodar no teu PC

Precisa de **Python 3.10+** e **ffmpeg** instalados.

```bash
pip install -r requirements.txt
```

Windows (PowerShell):
```powershell
$env:DISCORD_TOKEN = "cola_o_token_aqui"
python voice_bot.py
```

Linux/Mac:
```bash
DISCORD_TOKEN="cola_o_token_aqui" python3 voice_bot.py
```

Enquanto o PC estiver ligado e o programa rodando, o bot fica na call.
Fechou o programa = bot sai.

## Comandos

Todos funcionam com **barra** (`/`) e com **`!`**, tanto faz. A barra é mais
fácil: digita `/` no chat e o Discord mostra a lista.

| Comando | O que faz |
|---|---|
| `/call` | Entra na call de quem chamou. Se a pessoa não estiver em call, entra no canal de voz **🎧-MUSIC** |
| `/tocar <nome, link ou arquivo>` | Toca música: nome, **qualquer link de música** ou **arquivo do celular** (anexa mp3/wav/ogg/m4a/flac/mp4 no `/tocar`, ou manda `!tocar` com o arquivo anexado). Se já tiver tocando, **entra na fila** |
| `/fila` | Mostra o que tá tocando e a fila (máx. 20 esperando) |
| `/pular` | Pula pra próxima da fila |
| `/parar` | Para a música e **limpa a fila** |
| `/ajuda` | Lista os comandos, com botões 🇧🇷 Português / 🇺🇸 English / 🇪🇸 Español pra trocar o idioma da ajuda |

Qualquer membro pode usar, mas tem uma espera de 10 segundos entre um
`/tocar` e outro da mesma pessoa pra ninguém floodar a call. Tu (dono)
não tem essa espera.

### 🔊 Qualidade premium FULL HD (máxima)

O bot toca em **384kbps** (o teto do Discord; o padrão seria só
128kbps): encoder Opus em banda full, sinal de música, 48kHz estéreo.
Por cima disso, a cadeia de áudio é de estúdio:

- **Fonte escolhida a dedo**: na busca por nome, o bot compara os
  primeiros resultados e escolhe o de **maior bitrate real**, com
  bônus pra áudio oficial/Topic e fugindo de slowed/reverb/8D/cover
  (a menos que tu peça essa versão).
- **Normalização EBU R128 em -14 LUFS** (padrão YouTube/Spotify):
  música baixa sobe pro volume cheio e música estourada para de
  clipar/distocer.
- **Reamostragem SoXR precision 28** (resampler de estúdio) pra
  48kHz, com dither, e **limiter anti-clipping** antes do encoder.

O canal de voz é subido automaticamente até o teto que o boost do
servidor permite — **sem boost o Discord trava o canal em 96kbps**,
nível 1 libera 128, nível 2 libera 256 e nível 3 libera os 384
inteiros. Ou seja: pra ouvir os 384 de verdade no canal, o servidor
precisa de boost nível 3; sem boost o bot já manda no máximo (fonte,
cadeia e encoder full HD) e o canal segura no teto dele.

### 🎧 Música por qualquer link — como funciona (papinho reto)

Tu pode mandar **nome da música ou qualquer link de música**, até colado
no meio do texto de compartilhamento. Link encurtado (spotify.link,
link.deezer.com, apple.co, amzn.to...) o bot segue o redirect com timeout
curto só pra identificar a fonte.

- **YouTube/YouTube Music, SoundCloud e link genérico** que o yt-dlp sabe
  ler: toca **direto da fonte**.
- **Spotify, Deezer, Apple Music, Tidal e Amazon Music** não liberam o
  áudio pra bot tocar direto (DRM/login). Aí o bot descobre só o
  **nome e o artista** pelos metadados públicos do link (oEmbed, API
  pública do Deezer ou página pública — sem burlar DRM, login ou
  paywall) e toca a **faixa correspondente**. Playlist/álbum: toca a
  faixa correspondente que achar, não enfileira a playlist inteira.
- Se o bot não conseguir identificar a música pelo link, ele pede o
  nome dela no chat, sem despejar erro técnico.

**Fila:** se já tiver música tocando, o `/tocar` novo **enfileira** em vez
de recusar. Quando a faixa termina, a próxima toca sozinha. `/fila`
mostra a fila, `/pular` pula pra próxima e `/parar` para tudo e limpa a
fila (máx. 20 esperando). Repetir a mesma música em até 25 minutos usa
cache de busca, sem refazer a busca lenta.

Pra não ficar refém de bloqueio (o YouTube às vezes barra IP de hospedagem
pedindo "confirm you're not a bot"), o bot tenta o YouTube e, se barrar,
busca a faixa no **SoundCloud** — sem cookie de ninguém. Se o stream
morrer no começo (ex.: 403), ele tenta a outra fonte sozinho e, se a
faixa falhar de vez, pula pra próxima da fila sem travar. Se mesmo assim
não achar, ele avisa no chat de boa, sem despejar erro técnico.

## Segurança — lê isso aqui 🔒

- **Token é senha.** Quem pega o token controla o bot. Nunca manda no chat,
  no WhatsApp, em print, pra ninguém. Nem pra mim.
- O token fica **só** na aba Variables do Railway (ou no teu PC). Se um dia
  vazar, volta no Developer Portal e aperta **Reset Token** — o antigo morre na hora.
- Esse bot **não apaga mensagens** e não é administrador. Mesmo se alguém
  pegar o token dele, o estrago máximo é bagunçar a call — teu servidor e
  teus canais continuam seguros.
- Não dá permissão de Administrador pra ele "pra facilitar". Não precisa.

## Deu problema?

- **Bot online mas não responde comando:** confere se o **Message Content
  Intent** ficou ligado (Passo 1.5) e reinicia o serviço no Railway.
- **Ele entra na call mas fica mudo:** confere se o cargo dele tem permissão
  de **Falar** no canal de voz, e se o ffmpeg instalou (logs do Railway).
  No log, a linha `[call] entrei em ... cliente=VoiceClient(comum)` é o
  normal pra tocar música (o bot entra surdo de propósito: ele não
  escuta ninguém). **Causa conhecida de
  silêncio total:** `davey` 0.2.x com discord.py 2.7.1 — o bot toca e
  acende verde, mas ninguém ouve. O `requirements.txt` já prende
  `davey>=0.1.6,<0.2`; confere no log a linha `[versoes]` (tem que
  mostrar davey 0.1.x).
- **`/tocar` falha:** o bot tenta o YouTube e cai pro SoundCloud sozinho —
  inclusive se a música começar e a fonte barrar o áudio na hora (403),
  ele troca de fonte automaticamente e avisa no chat. Se avisar que não
  achou, tenta outro nome ou link do Spotify. O detalhe técnico fica nos
  logs do Railway, não no chat. O `/call` funciona independente disso.
- **Erro de token nos logs:** a variável `DISCORD_TOKEN` tá errada ou com
  espaço. Cola de novo, só o token pelado.
