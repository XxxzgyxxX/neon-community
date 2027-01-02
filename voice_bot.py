#!/usr/bin/env python3
"""ZGY VOZ - segundo bot da ZGY HUB, só de música na call.

Entra na call e toca música. NÃO escuta, NÃO transcreve, NÃO conversa
e NÃO fala texto (funções removidas a pedido do ZGY em 2026-12-31:
"só as funções de música"). Sem dependência de OPENAI_API_KEY.

Comandos (barra / e prefixo ! funcionam igual):
    /call  !call              entra na call de quem chamou (ou canal 🎧-MUSIC)
    /tocar  !tocar <busca>    toca música: nome, QUALQUER link de música
                              ou arquivo de áudio/vídeo do celular
                              (anexa no /tocar ou manda !tocar com o arquivo).
                              Se já tiver música tocando, entra na fila.
    /fila  !fila              mostra o que tá tocando e a fila
    /pular  !pular            pula pra próxima da fila
    /parar  !parar            para a música e limpa a fila
    /ajuda  !ajuda            lista os comandos (botões 🇧🇷/🇺🇸/🇪🇸 trocam o idioma)

Links: Spotify/Deezer/Apple Music/Tidal/Amazon Music não liberam o áudio
pra bot tocar direto (DRM/login). Então o bot descobre só o nome/artista
pelos metadados públicos do link (oEmbed/API/página pública, sem burlar
DRM, login ou paywall) e toca a faixa correspondente. YouTube, SoundCloud
e link genérico que o yt-dlp lê tocam direto da fonte, com fallback pra
busca pelo nome se a fonte barrar o stream. Link colado no meio de texto
de compartilhamento também funciona, e link encurtado é seguido com
timeout curto só pra identificar a fonte.

Música resiliente, sem cookie de ninguém e SEM loop infinito: tenta o
YouTube uma vez (player_client android_vr, o que passa no bloqueio) e, se
barrar, cai direto pra busca no SoundCloud. Timeouts duros em tudo
(socket 8s, busca total 45s) e resposta "Procurando..." na hora. Erro cru
nunca vai pro chat: só mensagem amigável; o detalhe fica no log.

Variáveis de ambiente:
    DISCORD_TOKEN   token do bot (obrigatório). Nunca cole no código!
"""


import asyncio
from collections import deque
import html as html_lib
import importlib.metadata
import ipaddress
import platform
import socket
import threading
import unicodedata
import ctypes.util
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

import discord
from discord import app_commands
from discord.ext import commands

# ---------------------------------------------------------------------------
# Configuração da ZGY HUB
# ---------------------------------------------------------------------------
GUILD_ID = 1557609252749705236          # ZGY HUB - COMMUNITY
VOICE_CHANNEL_ID = 1588805584965210172  # canal de voz 🎧-MUSIC (casa do bot)
OWNER_ID = 1493316170437099551          # ZGY (snyc.lua)
TRUSTED_BOT_ID = 1585327735155331215    # bot principal ZGY HUB (testes do Muse)

COOLDOWN_SECONDS = 10        # espera entre tocar da mesma pessoa
ARQUIVO_MAX_BYTES = 100 * 1024 * 1024  # teto de segurança p/ arquivo do celular
ARQUIVO_EXTS = {".mp3", ".wav", ".ogg", ".oga", ".opus", ".m4a", ".aac",
                ".flac", ".webm", ".mp4", ".mov", ".mkv", ".wma"}

# Qualidade PREMIUM máxima (pedido do ZGY: 360kbps; o teto do Discord
# é 384kbps em servidor boost nível 3, então o encoder vai em 384).
# O padrão do discord.py é só 128kbps — era o gargalo. O canal de voz
# também é subido automaticamente até o teto que o boost do servidor
# permite (sem boost: 96kbps; nível 1: 128; nível 2: 256; nível 3: 384).
AUDIO_BITRATE_KBPS = 384
AUDIO_CHANNEL_BITRATE = AUDIO_BITRATE_KBPS * 1000

GUILD = discord.Object(id=GUILD_ID)

intents = discord.Intents.default()
intents.message_content = True   # pra enxergar os comandos (!call etc.)
intents.voice_states = True      # pra saber em qual call a pessoa está


class ZgyVozBot(commands.Bot):
    async def process_commands(self, message):
        # Bots são ignorados, EXCETO o bot principal ZGY HUB: é ele que o
        # Muse usa pra testar (!call/!tocar) postando no chat.
        if message.author.bot and message.author.id != TRUSTED_BOT_ID:
            return
        ctx = await self.get_context(message)
        await self.invoke(ctx)

    async def setup_hook(self):
        # Botões de idioma da ajuda são persistentes: continuam funcionando
        # em mensagens antigas mesmo depois de reiniciar o bot.
        self.add_view(AjudaView())
        # Sincroniza os slash commands só nesta guild (aparece na hora,
        # sem esperar a sincronização global do Discord).
        try:
            synced = await self.tree.sync(guild=GUILD)
            print(f"Slash commands sincronizados: {[c.name for c in synced]}", flush=True)
        except Exception as e:
            print(f"Não consegui sincronizar slash commands ({e}). "
                  "Confere se o bot foi adicionado com o scope applications.commands.", flush=True)


bot = ZgyVozBot(command_prefix="!", intents=intents, help_command=None,
                activity=discord.Activity(type=discord.ActivityType.listening, name="𝘔𝘜𝘚𝘐𝘊 - 𝘗𝘙𝘌𝘔𝘐𝘜𝘔"),
                status=discord.Status.online)

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
_OPUS_TRIED = False


def _opus_candidates():
    seen, out = set(), []
    def add(x):
        if x and x not in seen:
            seen.add(x); out.append(x)
    add(os.environ.get("OPUS_LIB", "").strip() or None)
    add(ctypes.util.find_library("opus"))
    for name in ("libopus.so.0", "libopus.so", "opus"):
        add(name)
    # Railway/Nix: libopus fica em /nix/store/<hash>-libopus-*/lib/, fora do
    # caminho que o ctypes procura sozinho — por isso o glob explícito.
    for pat in ("/nix/store/*libopus*/lib/libopus.so.0",
                "/nix/store/*/lib/libopus.so.0",
                "/usr/lib/*/libopus.so.0", "/usr/lib/libopus.so.0",
                "/usr/local/lib/libopus.so.0", "/opt/*/lib/libopus.so.0"):
        for path in sorted(glob.glob(pat)):
            add(path)
    return out


def _ensure_opus():
    """Carrega a libopus de verdade (procurando no filesystem)."""
    global _OPUS_TRIED
    if discord.opus.is_loaded():
        return True
    _OPUS_TRIED = True
    for cand in _opus_candidates():
        try:
            discord.opus.load_opus(cand)
        except Exception:
            continue
        if discord.opus.is_loaded():
            print(f"[audio] libopus carregada de: {cand}", flush=True)
            return True
    print("[audio] libopus NÃO encontrada em nenhum caminho conhecido", flush=True)
    return False


def _ffmpeg_has_libopus():
    try:
        out = subprocess.run([FFMPEG, "-hide_banner", "-encoders"],
                             capture_output=True, text=True, timeout=10).stdout
        return any("libopus" in line for line in out.splitlines())
    except Exception as e:
        print(f"[audio] não consegui sondar encoders do ffmpeg: {e}", flush=True)
        return False


def _pkg_version(name):
    try:
        return importlib.metadata.version(name)
    except Exception:
        return "AUSENTE"


def _versions():
    return {
        "python": platform.python_version(),
        "discord.py": _pkg_version("discord.py"),
        "davey": _pkg_version("davey"),
        "PyNaCl": _pkg_version("PyNaCl"),
        "yt-dlp": _pkg_version("yt-dlp"),
    }


def _log_versions():
    v = _versions()
    print("[versoes] " + " ".join(f"{k}={val}" for k, val in v.items()), flush=True)
    # davey 0.2+ com discord.py 2.7.1 = frames sem DAVE = silencio total.
    if v["davey"].startswith("0.2"):
        print("[versoes] ALERTA: davey 0.2.x quebra o envio de voz no "
              "discord.py 2.7.1 (silencio). Pin: davey>=0.1.6,<0.2", flush=True)
    if v["davey"] == "AUSENTE":
        print("[versoes] ALERTA: davey AUSENTE - voz nao funciona sem DAVE", flush=True)


_AUDIO_FILTER_CHAIN = None


def _audio_filter_chain():
    """Cadeia "full HD" do ffmpeg, sondada uma vez (cache).

    1. loudnorm EBU R128 em -14 LUFS (padrão YouTube/Spotify): faixa
       baixa sobe pro volume cheio e faixa estourada para de clipar —
       o stream cru do yt-dlp NÃO vem normalizado, era metade da
       sensação de "qualidade ruim".
    2. aresample SoXR precision 28 (resampler de estúdio) pra 48kHz,
       com dither triangular_hp na conversão final.
    3. alimiter em 0.95: teto anti-clipping antes do encoder Opus.
    Cada peça só entra se o ffmpeg do servidor realmente suportar
    (sondagem com fonte nula); sem suporte, cai pro degrau abaixo
    em vez de o ffmpeg morrer e a call ficar muda.
    """
    global _AUDIO_FILTER_CHAIN
    if _AUDIO_FILTER_CHAIN is not None:
        return _AUDIO_FILTER_CHAIN

    def _probe(chain):
        try:
            r = subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i",
                 "sine=frequency=440:sample_rate=44100:duration=0.2",
                 "-af", chain, "-ar", "48000", "-ac", "2",
                 "-f", "null", "-"],
                capture_output=True, text=True, timeout=15)
            return r.returncode == 0
        except Exception:
            return False

    resample_soxr = ("aresample=48000:resampler=soxr:precision=28:"
                     "cheby=1:dither_method=triangular_hp")
    resample_swr = "aresample=48000:dither_method=triangular_hp"
    loud = "loudnorm=I=-14:TP=-1.5:LRA=11"
    limiter = "alimiter=limit=0.95:level=false"
    for chain in (f"{loud},{resample_soxr},{limiter}",
                  f"{loud},{resample_swr},{limiter}",
                  f"{resample_soxr},{limiter}",
                  f"{resample_swr},{limiter}",
                  resample_swr):
        if _probe(chain):
            _AUDIO_FILTER_CHAIN = chain
            break
    else:
        _AUDIO_FILTER_CHAIN = ""
    print(f"[audio] cadeia full HD: {_AUDIO_FILTER_CHAIN or '(nenhuma)'}",
          flush=True)
    return _AUDIO_FILTER_CHAIN


def _log_audio_env():
    _log_versions()
    print(f"[audio] ffmpeg={FFMPEG} existe={shutil.which('ffmpeg') is not None} "
          f"encoder_libopus={_ffmpeg_has_libopus()}", flush=True)
    _ensure_opus()
    print(f"[audio] opus carregado={discord.opus.is_loaded()} "
          f"fonte={'FFmpegPCMAudio' if discord.opus.is_loaded() else 'FFmpegOpusAudio'}",
          flush=True)
    _audio_filter_chain()


def _play_with_log(voice_client, label, source, before_options=None,
                   options=None, cleanup=None, on_fail=None, on_done=None):
    """Toca capturando o stderr do ffmpeg e logando duração + erro.

    Sem isso, ffmpeg sem encoder libopus morre em silêncio: play() retorna
    ok, o bot diz "tocando" e não sai som nenhum.
    """
    stderr_file = tempfile.TemporaryFile(mode="w+b")
    kwargs = {"executable": FFMPEG, "stderr": stderr_file}
    if before_options:
        kwargs["before_options"] = before_options
    # Premium: 48kHz estéreo sempre (taxa nativa do Opus/Discord, sem
    # downsample). No caminho Opus direto, encoder no máximo: VBR,
    # compression_level 10 (melhor qualidade), application audio.
    chain = _audio_filter_chain()
    premium = (f'-af "{chain}" -ar 48000 -ac 2' if chain
               else "-ar 48000 -ac 2")
    if _ensure_opus():
        kwargs["options"] = f"{options or ''} {premium}".strip()
        audio = discord.FFmpegPCMAudio(source, **kwargs)
        kind = "FFmpegPCMAudio+libopus"
    else:
        kwargs["options"] = (
            f"{options or ''} {premium} -vbr on -compression_level 10 "
            "-application audio -frame_duration 20 -cutoff 20000").strip()
        # bitrate explícito: o padrão do FFmpegOpusAudio é 128kbps.
        # NÃO passar codec="libopus": no discord.py isso vira "copy".
        audio = discord.FFmpegOpusAudio(
            source, bitrate=AUDIO_BITRATE_KBPS, **kwargs)
        kind = "FFmpegOpusAudio"
    started = time.monotonic()
    canal = getattr(voice_client, "channel", None)
    print(f"[{label}] play via {kind} premium={AUDIO_BITRATE_KBPS}kbps "
          f"canal={getattr(canal, 'name', '?')} "
          f"bitrate_canal={getattr(canal, 'bitrate', '?')}", flush=True)

    def _after(error):
        dur = time.monotonic() - started
        print(f"[{label}] reprodução terminou em {dur:.1f}s"
              + (f" erro={type(error).__name__}: {error}" if error else ""),
              flush=True)
        if error or dur < 2:
            try:
                stderr_file.seek(0)
                tail = stderr_file.read().decode("utf-8", "ignore").strip().splitlines()[-8:]
                for line in tail:
                    print(f"[{label}] ffmpeg: {line}", flush=True)
                if not tail:
                    print(f"[{label}] ffmpeg: (stderr vazio)", flush=True)
            except Exception as e:
                print(f"[{label}] não consegui ler stderr do ffmpeg: {e}", flush=True)
        try:
            stderr_file.close()
        except Exception:
            pass
        if cleanup:
            cleanup()
        # Morreu rápido com erro (ex.: 403 do googlevideo no ffmpeg)?
        # Avisa quem chamou pra tentar outra fonte. Roda na thread do
        # player: quem recebe agenda a corrotina no loop do bot.
        if on_fail is not None and error is not None and dur < 3:
            try:
                on_fail(dur, error)
            except Exception as e:
                print(f"[{label}] on_fail falhou: {e}", flush=True)
        # on_done roda DEPOIS do on_fail (mesma thread): a fila de música
        # usa isso pra avançar, e o on_fail marca fallback_pending antes
        # quando vai tentar outra fonte, pra não avançar duas vezes.
        if on_done is not None:
            try:
                on_done(dur, error)
            except Exception as e:
                print(f"[{label}] on_done falhou: {e}", flush=True)

    # Encoder Opus premium (caminho PCM): 384kbps, banda full (20kHz),
    # sinal "music" e sem FEC (FEC rouba bits do áudio; a 384kbps a
    # prioridade é qualidade). No caminho FFmpegOpusAudio esses kwargs
    # são ignorados pelo discord.py e vale o bitrate do ffmpeg acima.
    voice_client.play(
        audio, after=_after, application="audio",
        bitrate=AUDIO_BITRATE_KBPS, fec=False, bandwidth="full",
        signal_type="music")


_last_use = {}        # user_id -> timestamp do último tocar


def _cooldown(store, user_id, seconds):
    if user_id == OWNER_ID:
        return False  # o dono não tem espera
    now = time.monotonic()
    if now - store.get(user_id, 0) < seconds:
        return True
    store[user_id] = now
    return False


def on_cooldown(user_id):
    return _cooldown(_last_use, user_id, COOLDOWN_SECONDS)


# ---------------------------------------------------------------------------
# Fila de músicas
# ---------------------------------------------------------------------------
# Um servidor só, então um estado global basta. "current" é a faixa sendo
# resolvida ou tocando; "gen" invalida callbacks velhos (parar/pular/
# sair da call) pra fila nunca avançar duas vezes.
QUEUE_MAX = 20  # músicas esperando na fila (fora a que tá tocando)
_music = {
    "queue": deque(),   # itens esperando: dicts (busca, author, send, channel)
    "current": None,    # item resolvendo/tocando agora, ou None
    "gen": 0,           # geração da faixa atual
    "lock": asyncio.Lock(),
}


def _music_next_gen():
    _music["gen"] += 1
    return _music["gen"]


def _short(text, limit=80):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _music_title(item):
    return _short(item.get("display_titulo") or item.get("title")
                  or item.get("busca") or "música")


def _music_enqueue(item):
    """Enfileira; retorna a posição (1 = próxima) ou None se a fila lotou."""
    if len(_music["queue"]) >= QUEUE_MAX:
        return None
    _music["queue"].append(item)
    return len(_music["queue"])


def _music_pop_next():
    return _music["queue"].popleft() if _music["queue"] else None


def _music_clear():
    """Limpa fila + atual e invalida callbacks. Retorna (tinha_atual, n_fila)."""
    n = len(_music["queue"])
    _music["queue"].clear()
    had_current = _music["current"] is not None
    _music["current"] = None
    _music_next_gen()
    return had_current, n


def _music_prune_disconnected(guild):
    """Bot fora da call = fila morta: limpa pra não travar comando novo."""
    vc = guild.voice_client if guild else None
    if _music["current"] is not None and not (vc and vc.is_connected()):
        print("[fila] bot fora da call; limpando fila travada", flush=True)
        _music_clear()
        return True
    return False


# ---------------------------------------------------------------------------
# Voz: entrar na call pra tocar música
# ---------------------------------------------------------------------------

async def _unmute(guild, vc):
    """Loga o estado REAL; só mexe se estiver mutado de verdade.

    Antes chamava guild.change_voice_state() em TODA entrada/comando:
    isso reenvia o opcode 4 e pode renegociar a sessão de voz/DAVE no
    meio do caminho. O connect já vai com self_mute=False, então só
    corrigimos se o estado real mostrar mute.
    """
    st0 = guild.me.voice if guild and guild.me else None
    # self_deaf=True é de propósito (bot só toca música, não escuta);
    # só corrige self_mute, que impediria a música de sair.
    if st0 is not None and getattr(st0, "self_mute", False):
        try:
            await guild.change_voice_state(
                channel=vc.channel, self_mute=False, self_deaf=True)
            print("[call] estava self_mute; corrigi (self_deaf segue ligado)", flush=True)
        except Exception as e:
            print(f"[call] change_voice_state falhou: {e}", flush=True)
    await asyncio.sleep(0.5)
    st = guild.me.voice if guild and guild.me else None
    perms = vc.channel.permissions_for(guild.me) if guild and guild.me else None
    print(f"[call] estado real self_mute={getattr(st,'self_mute',None)} "
          f"self_deaf={getattr(st,'self_deaf',None)} mute={getattr(st,'mute',None)} "
          f"deaf={getattr(st,'deaf',None)} suppress={getattr(st,'suppress',None)} "
          f"connect={getattr(perms,'connect',None)} speak={getattr(perms,'speak',None)}",
          flush=True)
    # Se estiver server-mutado/suprimido, tenta tirar (precisa de permissão).
    if st is not None and (getattr(st,'mute',False) or getattr(st,'suppress',False)):
        try:
            await guild.me.edit(mute=False)
            print("[call] tentei tirar server-mute", flush=True)
        except Exception as e:
            print(f"[call] não consegui tirar server-mute: {e}", flush=True)

_bitrate_tentado = set()


async def _maximizar_bitrate_canal(guild, channel):
    """Sobe o bitrate do canal até o teto do boost do servidor.

    Sem boost o Discord trava em 96kbps; nível 1: 128, nível 2: 256,
    nível 3: 384. Se o servidor ganhar boost depois, o bot sobe o canal
    sozinho na próxima entrada (precisa de Gerenciar Canais; sem a
    permissão só loga e segue tocando).
    """
    try:
        limite = int(getattr(guild, "bitrate_limit", 96000) or 96000)
        alvo = min(AUDIO_CHANNEL_BITRATE, limite)
        atual = int(getattr(channel, "bitrate", 0) or 0)
        if atual >= alvo:
            print(f"[audio] canal {channel.name} bitrate={atual} "
                  f"(teto do servidor={limite})", flush=True)
            return
        chave = (channel.id, alvo)
        if chave in _bitrate_tentado:
            return
        _bitrate_tentado.add(chave)
        await channel.edit(
            bitrate=alvo,
            reason="ZGY MUSIC premium: bitrate máximo do canal")
        print(f"[audio] canal {channel.name} bitrate {atual} -> {alvo}",
              flush=True)
    except Exception as e:
        print(f"[audio] não consegui subir bitrate do canal "
              f"{getattr(channel, 'name', '?')}: {e} "
              "(sem Gerenciar Canais ou sem boost)", flush=True)


async def _connect_voice(guild, channel):
    await _maximizar_bitrate_canal(guild, channel)
    vc = await channel.connect(self_mute=False, self_deaf=True)
    await _unmute(guild, vc)
    return vc


async def ensure_voice(guild, author, send):
    """Garante que o bot está na call de quem chamou (ou no canal 🎧-MUSIC)."""
    voice_client = guild.voice_client if guild else None
    if voice_client and voice_client.is_connected():
        # Se quem chamou está em OUTRA call, muda pra call dele. Sem isso o
        # bot ficava preso no canal antigo respondendo "Cheguei! Tô na call
        # ZGY HUB" pra quem chamou do canal VOICE (bug visto em 2026-12-31).
        author_channel = None
        if getattr(author, "voice", None) and author.voice.channel:
            author_channel = author.voice.channel
        if author_channel is not None and voice_client.channel.id != author_channel.id:
            try:
                await _maximizar_bitrate_canal(guild, author_channel)
                await voice_client.move_to(author_channel)
                print(f"[call] mudei pra call de quem chamou: {author_channel.name}",
                      flush=True)
            except Exception as e:
                print(f"[call] não consegui mudar de canal: {e}", flush=True)
                await send("Não consegui entrar na tua call 😅 Confere se tenho "
                           "permissão de Ver, Conectar e Falar nesse canal.")
                return None
        print("[call] já na call cliente=VoiceClient(comum)", flush=True)
        await _unmute(guild, voice_client)
        return voice_client

    channel = None
    if getattr(author, "voice", None) and author.voice.channel:
        channel = author.voice.channel
    else:
        channel = bot.get_channel(VOICE_CHANNEL_ID)

    if channel is None:
        await send("Não achei um canal de voz pra entrar. Entra numa call e chama de novo!")
        return None

    try:
        return await _connect_voice(guild, channel)
    except discord.ClientException:
        return guild.voice_client
    except Exception as e:
        print(f"[call] não consegui entrar na call: {e}", flush=True)
        await send("Não consegui entrar na call 😅 Confere se tenho permissão de Conectar e Falar.")
        return None


def _stop_playing(voice_client):
    stop = getattr(voice_client, "stop_playing", None) or voice_client.stop
    stop()


# ---------------------------------------------------------------------------
# Spotify: resolve nome/artista pelo oEmbed público (sem credencial)
# ---------------------------------------------------------------------------
SPOTIFY_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?(track|playlist|album)/([A-Za-z0-9]+)"
    r"|spotify:(track|playlist|album):([A-Za-z0-9]+))"
)


def _spotify_oembed(url):
    api = "https://open.spotify.com/oembed?url=" + urllib.parse.quote(url, safe="")
    req = urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _spotify_artist(tipo, sid):
    """Artista da faixa pela página embed pública (oEmbed só traz o título)."""
    if tipo != "track":
        return None
    req = urllib.request.Request(
        f"https://open.spotify.com/embed/track/{sid}",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        html = resp.read().decode("utf-8", "ignore")
    m = re.search(r'"artists":\[\{"name":"([^"]+)"', html)
    return m.group(1) if m else None


async def resolve_spotify(busca):
    """Se a busca for link do Spotify, retorna (tipo, titulo) ou None."""
    m = SPOTIFY_RE.search(busca)
    if not m:
        return None
    tipo = m.group(1) or m.group(3)
    sid = m.group(2) or m.group(4)
    url = f"https://open.spotify.com/{tipo}/{sid}"
    try:
        data = await asyncio.to_thread(_spotify_oembed, url)
    except Exception:
        return (tipo, None)
    titulo = (data.get("title") or "").strip() or None
    if titulo:
        try:
            artista = await asyncio.to_thread(_spotify_artist, tipo, sid)
        except Exception:
            artista = None
        if artista and artista.lower() not in titulo.lower():
            titulo = f"{titulo} - {artista}"
    return (tipo, titulo)


# ---------------------------------------------------------------------------
# Qualquer link de música: extrai a URL, identifica a fonte e resolve
# nome/artista por metadados públicos quando a fonte não libera o áudio
# (DRM/login). Nada de burlar DRM, login ou paywall: metadado público só.
# ---------------------------------------------------------------------------
URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"'()\[\]{}]+"
    r"|(?:open\.spotify\.com|spotify\.link|music\.youtube\.com|youtube\.com"
    r"|youtu\.be|soundcloud\.com|on\.soundcloud\.com|deezer\.com"
    r"|link\.deezer\.com|music\.apple\.com|tidal\.com|listen\.tidal\.com"
    r"|music\.amazon\.[a-z.]+)/[^\s<>\"'()\[\]{}]*"
    r"|spotify:(?:track|playlist|album):[A-Za-z0-9]+",
    re.I,
)

# Fontes que só entregam metadado (áudio com DRM/login): busca a faixa
# correspondente na cadeia YouTube/SoundCloud pelo nome+artista.
METADATA_ONLY_SOURCES = ("Spotify", "Deezer", "Apple Music", "Tidal",
                         "Amazon Music")
# Hosts curtos/share que precisam seguir redirect pra identificar a fonte.
_SHORT_LINK_HOSTS = ("spotify.link", "link.deezer.com", "deezer.page.link",
                     "apple.co", "amzn.to", "on.soundcloud.com",
                     "soundcloud.app.goo.gl", "lnk.to", "song.link",
                     "album.link")


def extract_first_url(text):
    """Primeira URL do texto (mesmo colada em texto de compartilhamento)."""
    m = URL_RE.search(text or "")
    if not m:
        return None
    url = m.group(0).rstrip(".,!?;:")
    if url.lower().startswith("spotify:"):
        _app, tipo, sid = url.split(":", 2)
        return f"https://open.spotify.com/{tipo}/{sid}"
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _url_host(url):
    return (urllib.parse.urlparse(url).hostname or "").lower()


def _host_is(host, *domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def _classify_music_host(url):
    """Nome da fonte pelo host (e caminho, no caso Amazon), ou None."""
    host = _url_host(url)
    path = urllib.parse.urlparse(url).path.lower()
    if _host_is(host, "open.spotify.com", "spotify.link"):
        return "Spotify"
    if _host_is(host, "music.youtube.com"):
        return "YouTube Music"
    if _host_is(host, "youtube.com", "youtu.be"):
        return "YouTube"
    if _host_is(host, "soundcloud.com", "soundcloud.app.goo.gl"):
        return "SoundCloud"
    if _host_is(host, "deezer.com", "deezer.page.link"):
        return "Deezer"
    if _host_is(host, "music.apple.com", "apple.co"):
        return "Apple Music"
    if _host_is(host, "tidal.com"):
        return "Tidal"
    if host.startswith("music.amazon.") or (
            _host_is(host, "amazon.com", "amazon.com.br", "amazon.co.uk",
                     "amazon.de", "amzn.to")
            and ("/dp/" in path or "music" in path or host == "amzn.to")):
        return "Amazon Music"
    return None


def _is_safe_public_url(url, resolver=None):
    """Só http/https pra host público (anti-SSRF em link que a galera cola).

    Bloqueia localhost, .local/.internal e IP privado/loopback/link-local,
    resolvendo o DNS antes. Redirect pra host inseguro também é barrado
    (ver _SafeRedirectHandler).
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host or host == "localhost" or host.endswith((".local", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass  # não é IP literal: resolve o DNS
    try:
        infos = (resolver or socket.getaddrinfo)(
            host, parsed.port or (443 if parsed.scheme == "https" else 80),
            proto=socket.IPPROTO_TCP)
        ips = [info[4][0] for info in infos]
        return bool(ips) and all(ipaddress.ip_address(ip).is_global
                                  for ip in ips)
    except Exception:
        return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_safe_public_url(newurl):
            raise urllib.error.URLError(f"redirect inseguro bloqueado: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_public(url, timeout=8):
    if not _is_safe_public_url(url):
        raise urllib.error.URLError(f"URL não pública bloqueada: {url}")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
    })
    return opener.open(req, timeout=timeout)


def _fetch_public_page(url, timeout=8, max_bytes=131072):
    """Segue redirect com segurança; retorna (url_final, html, content_type)."""
    with _open_public(url, timeout=timeout) as resp:
        final = resp.geturl()
        ctype = resp.headers.get_content_type()
        html_text = ""
        if ctype.startswith("text/") or ctype in ("application/json",
                                                  "application/xhtml+xml"):
            html_text = resp.read(max_bytes).decode("utf-8", "ignore")
        return final, html_text, ctype


def _fetch_json(url, timeout=8):
    with _open_public(url, timeout=timeout) as resp:
        return json.loads(resp.read(262144).decode("utf-8", "ignore"))


def _parse_page_title(html_text):
    """og:title / twitter:title / <title> da página pública, ou None."""
    if not html_text:
        return None
    patterns = (
        r'<meta[^>]+(?:property|name)=["\'](?:og:title|twitter:title)["\']'
        r'[^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\']'
        r'[^>]+(?:property|name)=["\'](?:og:title|twitter:title)["\']',
        r"<title[^>]*>([^<]+)</title>",
    )
    for pat in patterns:
        m = re.search(pat, html_text, re.I | re.S)
        if m:
            titulo = " ".join(html_lib.unescape(m.group(1)).split())
            if titulo:
                return titulo
    return None


def _clean_music_title(titulo, fonte=None):
    """Tira o rabo da plataforma do título e deixa 'música - artista'."""
    if not titulo:
        return None
    titulo = " ".join(str(titulo).split()).strip(" ‎")
    titulo = re.sub(
        r"\s*(?:\||-|–|—)\s*(?:Spotify|YouTube(?: Music)?|SoundCloud|Deezer"
        r"|Apple Music|TIDAL|Tidal|Amazon Music(?: Unlimited)?)\s*$",
        "", titulo)
    titulo = re.sub(r"\s+on\s+(?:Apple Music|TIDAL|Amazon Music|Spotify)\s*$",
                    "", titulo)
    # Apple/Tidal: "Música by Artista" / "Música - Single by Artista"
    m = re.match(r"^(.+?)(?:\s*-\s*(?:Single|EP|Album))?\s+by\s+(.+)$", titulo)
    if m and fonte in ("Apple Music", "Tidal", "Amazon Music"):
        titulo = f"{m.group(1).strip()} - {m.group(2).strip()}"
    return titulo.strip() or None


def _title_from_slug(url):
    """Nome pelo slug da URL (ex.: music.apple.com/.../song/<slug>/<id>)."""
    parts = [p for p in urllib.parse.urlparse(url).path.split("/") if p]
    for i, part in enumerate(parts[:-1]):
        if part.lower() in ("song", "track", "album") and i + 1 < len(parts):
            slug = urllib.parse.unquote(parts[i + 1]).replace("-", " ").strip()
            if slug and not slug.isdigit():
                return slug
    return None


def _combine_title_artist(titulo, artista):
    titulo = (titulo or "").strip() or None
    artista = (artista or "").strip() or None
    if titulo and artista and artista.lower() not in titulo.lower():
        return f"{titulo} - {artista}"
    return titulo


def _deezer_title(url):
    """Nome+artista pela API pública do Deezer (sem login)."""
    m = re.search(r"deezer\.com/(?:[a-z]{2}/)?(track|album|playlist)/(\d+)",
                  url, re.I)
    if not m:
        return None
    data = _fetch_json(f"https://api.deezer.com/{m.group(1)}/{m.group(2)}")
    return _combine_title_artist(data.get("title"),
                                 (data.get("artist") or {}).get("name"))


def _soundcloud_title(url):
    """Nome+artista pelo oEmbed público do SoundCloud."""
    api = ("https://soundcloud.com/oembed?format=json&url="
           + urllib.parse.quote(url, safe=""))
    data = _fetch_json(api)
    return _combine_title_artist(data.get("title"), data.get("author_name"))


async def resolve_music_link(busca):
    """Identifica um link de música qualquer. Retorna dict ou None (sem link).

    Dict: url (final), fonte, titulo (nome+artista ou None), tocar_busca
    (o que mandar pro extract_track: URL direta ou nome pra buscar),
    direct (toca da própria fonte), metadata_only, tipo (track/album/...).
    Link que não identifica: titulo None e tocar_busca None nas fontes
    só-metadado (quem chama pede o nome), ou direct genérico pro yt-dlp
    tentar ler.
    """
    url = extract_first_url(busca)
    if not url:
        return None
    fonte = _classify_music_host(url)
    host = _url_host(url)
    final, page_html = url, None
    canonical = (
        _host_is(host, "open.spotify.com", "youtube.com", "youtu.be",
                 "music.youtube.com", "deezer.com", "music.apple.com",
                 "tidal.com")
        or host == "soundcloud.com" or host.startswith("music.amazon."))
    if not canonical or host in _SHORT_LINK_HOSTS:
        # Encurtado/share ou desconhecido: segue o redirect (timeout
        # curto, só http/https público) pra saber onde ele cai.
        try:
            final, page_html, _ctype = await asyncio.wait_for(
                asyncio.to_thread(_fetch_public_page, url), timeout=12)
        except Exception as e:
            print(f"[link] não segui redirect de {url!r}: {e}", flush=True)
            final, page_html = url, None
        fonte = _classify_music_host(final) or fonte or "link"
    fonte = fonte or "link"
    titulo, tipo = None, None
    try:
        if fonte == "Spotify":
            spotify = await asyncio.wait_for(resolve_spotify(final), timeout=15)
            if spotify:
                tipo, titulo = spotify
        elif fonte in ("YouTube", "YouTube Music"):
            m = YOUTUBE_URL_RE.search(final)
            if m:
                titulo = await asyncio.wait_for(
                    asyncio.to_thread(_youtube_title, m.group(1)), timeout=12)
        elif fonte == "SoundCloud":
            titulo = await asyncio.wait_for(
                asyncio.to_thread(_soundcloud_title, final), timeout=12)
        elif fonte == "Deezer":
            titulo = await asyncio.wait_for(
                asyncio.to_thread(_deezer_title, final), timeout=12)
        if not titulo and fonte in ("Apple Music", "Tidal", "Amazon Music",
                                    "Deezer", "link"):
            if page_html is None and fonte != "link":
                try:
                    _f, page_html, _c = await asyncio.wait_for(
                        asyncio.to_thread(_fetch_public_page, final), timeout=12)
                except Exception as e:
                    print(f"[link] página pública de {fonte} falhou: {e}",
                          flush=True)
            titulo = _clean_music_title(_parse_page_title(page_html), fonte)
        if not titulo and fonte in ("Apple Music", "link"):
            # Slug só é nome de verdade no Apple Music/genérico; em
            # Spotify/Deezer/Tidal o pedaço da URL é ID, não título.
            titulo = _title_from_slug(final)
    except Exception as e:
        print(f"[link] metadados de {fonte} falharam pra {final!r}: {e}",
              flush=True)
        if not titulo and fonte in ("Apple Music", "link"):
            titulo = _title_from_slug(final)
    metadata_only = fonte in METADATA_ONLY_SOURCES
    print(f"[link] fonte={fonte} titulo={titulo!r} url_final={final!r}",
          flush=True)
    return {
        "url": final,
        "fonte": fonte,
        "titulo": titulo,
        "tipo": tipo,
        "metadata_only": metadata_only,
        "direct": not metadata_only,
        # Só-metadado sem título = não identificado: não busca o link cru.
        "tocar_busca": titulo if metadata_only else final,
    }


# ---------------------------------------------------------------------------
# Música: extração resiliente (YouTube multi-cliente -> SoundCloud)
# ---------------------------------------------------------------------------
# Só android_vr: é o cliente que passa no bloqueio "sign in to confirm
# you're not a bot". Tentar 5 clientes em série no IP do Railway levava
# minutos (cada um faz várias requisições) = "loop infinito carregando".
YOUTUBE_PLAYER_CLIENTS = ["android_vr"]
SEARCH_TIMEOUT = 45  # teto total da busca, em segundos
YOUTUBE_URL_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?[^ ]*v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{6,})"
)


def _ydl_extract(query, player_client=None):
    """Extrai info com yt-dlp. Retorna dict com url/title ou None."""
    import yt_dlp

    opts = {
        # Premium: sempre a maior qualidade de áudio que a fonte libera
        # (ordenar por bitrate de áudio primeiro; Opus desempata).
        "format": "bestaudio/best",
        "format_sort": ["abr", "acodec:opus", "asr"],
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 8,
        "retries": 1,
        "fragment_retries": 1,
        "extractor_retries": 0,
        "ignoreerrors": True,  # pula resultado quebrado/DRM em busca com vários
    }
    if player_client:
        opts["extractor_args"] = {"youtube": {"player_client": [player_client]}}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=False)
    if not info:
        return None
    if "entries" in info:
        entries = [e for e in (info.get("entries") or []) if e and e.get("url")]
        if not entries:
            return None
        # Full HD: entre os resultados da busca, NÃO pega cegamente o
        # primeiro — pontua por bitrate real da fonte, com bônus pra
        # áudio oficial/Topic e penalidade pra versão alterada
        # (slowed/reverb/8D/bass boosted/cover/karaoke/live), que é
        # onde a qualidade percebida morre. Posição na busca desempata
        # (relevância), e o que a pessoa pediu explicitamente não é
        # penalizado (pediu slowed? toca slowed).
        pedido = str(query or "").lower()

        def _score(pos, e):
            abr = e.get("abr") or e.get("tbr") or 0
            titulo = str(e.get("title") or "").lower()
            canal = str(e.get("channel") or e.get("uploader") or "").lower()
            s = float(abr) - pos * 12
            if "official audio" in titulo or "áudio oficial" in titulo \
                    or canal.endswith(" - topic"):
                s += 35
            for ruim in ("slowed", "reverb", "8d", "bass boosted",
                         "cover", "karaoke", "nightcore", "sped up",
                         "ao vivo", "live at", "remix"):
                if ruim in titulo and ruim not in pedido:
                    s -= 45
            return s

        info = max(enumerate(entries), key=lambda p: _score(p[0], p[1]))[1]
        print(f"[tocar] busca: {len(entries)} resultados, escolhido "
              f"{info.get('title')!r} abr={info.get('abr')}", flush=True)
    if not info.get("url"):
        return None
    print(f"[tocar] fonte premium: abr={info.get('abr')} "
          f"tbr={info.get('tbr')} acodec={info.get('acodec')} "
          f"asr={info.get('asr')} formato={info.get('format_id')}",
          flush=True)
    return info


def _youtube_title(video_id):
    """Nome/artista do vídeo pelo oEmbed público (pra buscar no SoundCloud)."""
    url = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
        f"https://www.youtube.com/watch?v={video_id}", safe=""
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    titulo = (data.get("title") or "").strip()
    autor = (data.get("author_name") or "").strip()
    if titulo and autor and autor.lower() not in titulo.lower():
        return f"{titulo} {autor}"
    return titulo or None


def _extract_track_uncached(busca, excluir=None, nome_fallback=None,
                            fonte_direta="link"):
    """Acha uma faixa tocável. Retorna (stream_url, titulo, fonte) ou None.

    Cadeia sem loop infinito: link direto que o yt-dlp lê (YouTube,
    SoundCloud, genérico) ou busca por nome no YouTube (android_vr, o
    cliente que passa no bloqueio) e, se barrar, busca no SoundCloud.
    nome_fallback é o nome+artista vindo dos metadados do link, pra
    buscar a faixa correspondente quando a fonte direta falha.
    Erros vão só pro log do servidor, nunca pro chat.
    """
    t0 = time.monotonic()
    deadline = t0 + SEARCH_TIMEOUT
    print(f"[tocar] buscando {busca!r} excluir={excluir} "
          f"nome_fallback={nome_fallback!r}", flush=True)
    is_url = busca.startswith("http://") or busca.startswith("https://")
    yt_match = YOUTUBE_URL_RE.search(busca)
    is_youtube = bool(yt_match) or "youtube.com" in busca or "youtu.be" in busca
    nome = nome_fallback or (None if is_url else busca)
    if nome is None and yt_match:
        try:
            nome = _youtube_title(yt_match.group(1))
        except Exception as e:
            print(f"[tocar] oEmbed do YouTube falhou: {e}", flush=True)

    def _try_youtube(query):
        for client in YOUTUBE_PLAYER_CLIENTS:
            if time.monotonic() > deadline:
                print("[tocar] estourou o teto de tempo antes do YouTube",
                      flush=True)
                return None
            try:
                info = _ydl_extract(query, player_client=client)
            except Exception as e:
                print(f"[tocar] YouTube client={client} falhou: {e}",
                      flush=True)
                continue
            if info:
                print(f"[tocar] YouTube client={client} OK em "
                      f"{time.monotonic()-t0:.1f}s: {info.get('title')}",
                      flush=True)
                return info["url"], info.get("title", "música"), "YouTube"
            print(f"[tocar] YouTube client={client} sem resultado em "
                  f"{time.monotonic()-t0:.1f}s pra: {busca!r}", flush=True)
        return None

    def _try_direct():
        if time.monotonic() >= deadline:
            return None
        try:
            info = _ydl_extract(busca)
        except Exception as e:
            print(f"[tocar] link direto ({fonte_direta}) falhou: {e}",
                  flush=True)
            return None
        if info:
            print(f"[tocar] link direto ({fonte_direta}) OK em "
                  f"{time.monotonic()-t0:.1f}s: {info.get('title')}",
                  flush=True)
            return info["url"], info.get("title", "música"), fonte_direta
        return None

    def _try_soundcloud():
        if not nome or time.monotonic() >= deadline:
            return None
        try:
            info = _ydl_extract(f"scsearch5:{nome}")
        except Exception as e:
            print(f"[tocar] SoundCloud falhou: {e}", flush=True)
            return None
        if info:
            print(f"[tocar] SoundCloud OK em {time.monotonic()-t0:.1f}s: "
                  f"{info.get('title')}", flush=True)
            return info["url"], info.get("title", "música"), "SoundCloud"
        return None

    # Ordem por tipo de pedido, sempre respeitando a fonte excluída
    # (fallback quando o stream da fonte anterior morreu rápido).
    if is_youtube:
        steps = [("YouTube", lambda: _try_youtube(busca)),
                 ("SoundCloud", _try_soundcloud)]
    elif is_url:
        # Link direto primeiro (SoundCloud/genérico); se barrar, busca a
        # faixa pelo nome dos metadados no YouTube e depois SoundCloud.
        steps = [(fonte_direta, _try_direct),
                 ("YouTube", lambda: _try_youtube(f"ytsearch3:{nome}")
                  if nome else None),
                 ("SoundCloud", _try_soundcloud)]
    else:
        steps = [("YouTube", lambda: _try_youtube(f"ytsearch3:{nome}")),
                 ("SoundCloud", _try_soundcloud)]
    for fonte_step, step in steps:
        if excluir and (excluir == fonte_step
                        or (fonte_step == fonte_direta and excluir == "link")):
            continue
        resultado = step()
        if resultado:
            return resultado
    print(f"[tocar] nada tocável em {time.monotonic()-t0:.1f}s pra: {busca!r}",
          flush=True)
    return None


# Cache de busca em memória: repetir a mesma música não refaz a busca
# lenta. TTL curto porque stream URL expira (googlevideo/SoundCloud).
EXTRACT_CACHE_TTL = 25 * 60  # 25 minutos
EXTRACT_CACHE_MAX = 100
_extract_cache = {}  # chave -> (expira_em_monotonic, resultado)
_extract_cache_lock = threading.Lock()


def _cache_key(busca, excluir=None, nome_fallback=None):
    def norm(texto):
        texto = unicodedata.normalize("NFKD", str(texto or "").lower())
        texto = "".join(c for c in texto if not unicodedata.combining(c))
        return " ".join(texto.split())
    return (norm(busca), excluir or "", norm(nome_fallback))


def _extract_cache_get(key, now=None):
    now = time.monotonic() if now is None else now
    with _extract_cache_lock:
        hit = _extract_cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
        if hit:
            del _extract_cache[key]
    return None


def _extract_cache_put(key, resultado, now=None):
    if not resultado:
        return
    now = time.monotonic() if now is None else now
    with _extract_cache_lock:
        # Poda expirados e limita o tamanho (tira o mais velho).
        for k in [k for k, v in _extract_cache.items() if v[0] <= now]:
            del _extract_cache[k]
        while len(_extract_cache) >= EXTRACT_CACHE_MAX:
            _extract_cache.pop(next(iter(_extract_cache)), None)
        _extract_cache[key] = (now + EXTRACT_CACHE_TTL, resultado)


def _extract_cache_evict(busca, excluir=None, nome_fallback=None):
    """Stream morreu rápido (403 etc.): não reutiliza essa URL do cache."""
    key = _cache_key(busca, excluir, nome_fallback)
    with _extract_cache_lock:
        if _extract_cache.pop(key, None) is not None:
            print(f"[tocar] cache evict pra {busca!r} excluir={excluir}",
                  flush=True)


def extract_track(busca, excluir=None, nome_fallback=None,
                  fonte_direta="link"):
    """extract_track com cache (thread-safe, TTL de 25min)."""
    key = _cache_key(busca, excluir, nome_fallback)
    cached = _extract_cache_get(key)
    if cached:
        print(f"[tocar] cache hit pra {busca!r} excluir={excluir} "
              f"(fonte {cached[2]}: {cached[1]})", flush=True)
        return cached
    resultado = _extract_track_uncached(busca, excluir, nome_fallback,
                                        fonte_direta)
    _extract_cache_put(key, resultado)
    return resultado


# ---------------------------------------------------------------------------
# Ações compartilhadas (prefixo ! e slash / chamam as mesmas funções)
# ---------------------------------------------------------------------------
def _arquivo_info(arquivo):
    """Valida anexo do celular; retorna (url, titulo) ou (None, erro)."""
    if arquivo is None:
        return None, None
    nome = getattr(arquivo, "filename", "") or "arquivo"
    ext = os.path.splitext(nome)[1].lower()
    ctype = (getattr(arquivo, "content_type", "") or "").lower()
    if ext not in ARQUIVO_EXTS and not ctype.startswith(("audio/", "video/")):
        return None, ("Esse arquivo não parece música 😅 Manda áudio/vídeo "
                      "(mp3, wav, ogg, m4a, flac, mp4...) do celular.")
    tamanho = getattr(arquivo, "size", 0) or 0
    if tamanho > ARQUIVO_MAX_BYTES:
        return None, "Arquivo grande demais 😅 Manda um de até 100 MB."
    titulo = os.path.splitext(os.path.basename(nome))[0].strip() or "arquivo do celular"
    return (getattr(arquivo, "url", None), titulo), None


async def do_call(guild, author, send):
    voice_client = await ensure_voice(guild, author, send)
    if voice_client:
        await send(f"Cheguei! Tô na call **{voice_client.channel.name}**. "
                   "Manda `/tocar` com o nome ou link da música.")



async def _announce(item, msg):
    """Anuncia o andamento da faixa.

    Faixa que começou na hora responde editando a mensagem do comando
    (slash: "Procurando..." vira "Tocando agora"); faixa que esperou na
    fila anuncia no canal de texto, porque a interação slash expira.
    """
    send, channel = item.get("send"), item.get("channel")
    ordem = [(send, "send"), (channel.send if channel else None, "canal")] \
        if item.get("via_send") else \
        [(channel.send if channel else None, "canal"), (send, "send")]
    for fn, nome in ordem:
        if fn is None:
            continue
        try:
            await fn(msg)
            return
        except Exception as e:
            print(f"[fila] anunciar via {nome} falhou: {e}", flush=True)


def _music_still_current(item, gen):
    return _music["current"] is item and _music["gen"] == gen


async def _music_advance(guild, expected_gen=None):
    """Toca a próxima da fila (ou limpa o atual se acabou).

    expected_gen protege contra avanço duplicado: se parar/pular já
    mexeu na geração, este avanço velho desiste.
    """
    async with _music["lock"]:
        if expected_gen is not None and _music["gen"] != expected_gen:
            return
        item = _music_pop_next()
        if item is None:
            _music["current"] = None
            _music_next_gen()
            print("[fila] fila acabou", flush=True)
            return
        _music["current"] = item
        gen = _music_next_gen()
    print(f"[fila] próxima da fila: {item['busca']!r} "
          f"(restam {len(_music['queue'])})", flush=True)
    await _announce(item, f"▶️ Próxima da fila: **{_music_title(item)}**")
    await _resolve_and_play(guild, item, gen)


async def _play_resultado(guild, item, gen, resultado,
                          ja_eh_fallback=False, excluir_usado=None):
    """Toca o resultado extraído; fim/falha avança a fila sem travar."""
    stream_url, title, fonte = resultado
    item["title"], item["fonte"] = title, fonte
    item["fallback_pending"] = False
    vc = guild.voice_client
    if vc is None or not vc.is_connected():
        vc = await ensure_voice(guild, item["author"], item["send"])
        if not vc:
            await _music_advance(guild, expected_gen=gen)
            return
    # Espera a faixa anterior terminar de verdade antes de tocar.
    for _ in range(60):  # até ~30s
        if not _music_still_current(item, gen):
            print(f"[fila] {title!r} foi pulada/parada antes de tocar",
                  flush=True)
            return
        if not vc.is_playing():
            break
        await asyncio.sleep(0.5)
    if vc.is_playing():
        _stop_playing(vc)
        await asyncio.sleep(0.5)
    if not _music_still_current(item, gen):
        return

    def _on_fail(dur, error):
        # Roda na thread do player, antes do _on_done: marca o fallback
        # pra fila não avançar enquanto tenta a outra fonte.
        _extract_cache_evict(item["tocar_busca"], excluir_usado,
                             item.get("nome_fallback"))
        if ja_eh_fallback or fonte not in ("YouTube", "SoundCloud", "link"):
            asyncio.run_coroutine_threadsafe(
                _announce(item, "Achei a música, mas a fonte barrou a "
                                "reprodução 😅 Pulando pra próxima da fila "
                                "se tiver."), bot.loop)
            return
        item["fallback_pending"] = True
        asyncio.run_coroutine_threadsafe(
            _fallback(guild, item, gen, fonte), bot.loop)

    def _on_done(dur, error):
        if item.get("fallback_pending"):
            return  # o fallback assume esta faixa; fila não avança ainda
        if not _music_still_current(item, gen):
            return  # parar/pular/sair já cuidou da fila
        print(f"[fila] faixa terminou ({title!r}, {dur:.1f}s); avançando",
              flush=True)
        asyncio.run_coroutine_threadsafe(
            _music_advance(guild, expected_gen=gen), bot.loop)

    try:
        _play_with_log(
            vc, "tocar", stream_url,
            before_options=(
                "-nostdin -reconnect 1 -reconnect_streamed 1 "
                "-reconnect_delay_max 5 "
                '-user_agent "Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/131.0.0.0 Safari/537.36"'),
            options="-vn", on_fail=_on_fail, on_done=_on_done)
        print(f"[tocar] play() ok via {fonte}: {title}", flush=True)
    except Exception as e:
        print(f"[tocar] falha ao tocar: {type(e).__name__}: {e}", flush=True)
        _log_audio_env()
        _extract_cache_evict(item["tocar_busca"], excluir_usado,
                             item.get("nome_fallback"))
        await _announce(item, "Achei a música, mas não consegui tocar ela "
                              "na call 😅 Pulando pra próxima da fila se tiver.")
        await _music_advance(guild, expected_gen=gen)
        return
    if item.get("display_titulo"):
        await _announce(item, f"Tocando agora: **{item['display_titulo']}** "
                              f"🎵 (via {fonte}: {title})")
    else:
        await _announce(item, f"Tocando agora: **{title}** 🎵 (via {fonte})")


async def _fallback(guild, item, gen, fonte_que_falhou):
    """Stream morreu rápido: tenta a outra fonte, sem travar a fila."""
    if not _music_still_current(item, gen):
        return
    outra = {"YouTube": "SoundCloud", "SoundCloud": "YouTube"}.get(
        fonte_que_falhou, "YouTube/SoundCloud")
    print(f"[tocar] playback via {fonte_que_falhou} morreu rápido; "
          f"tentando {outra}", flush=True)
    await _announce(item, f"⚠️ A fonte {fonte_que_falhou} barrou o áudio. "
                          f"Tentando pelo {outra}...")
    try:
        alt = await asyncio.wait_for(
            asyncio.to_thread(extract_track, item["tocar_busca"],
                              fonte_que_falhou, item.get("nome_fallback"),
                              item.get("fonte_direta", "link")),
            timeout=SEARCH_TIMEOUT + 5)
    except Exception as e:
        print(f"[tocar] fallback {outra} falhou: {e}", flush=True)
        alt = None
    item["fallback_pending"] = False
    if not _music_still_current(item, gen):
        return
    if not alt:
        await _announce(item, "Eita, a outra fonte também não achou 😅 "
                              "Pulando pra próxima da fila se tiver.")
        await _music_advance(guild, expected_gen=gen)
        return
    await _play_resultado(guild, item, gen, alt, ja_eh_fallback=True,
                          excluir_usado=fonte_que_falhou)


async def _resolve_and_play(guild, item, gen):
    """Resolve link/nome/arquivo, extrai e toca. Falha avisa e avança."""
    if item.get("arquivo_url"):
        await _play_resultado(
            guild, item, gen,
            (item["arquivo_url"], item.get("display_titulo") or item["busca"],
             "arquivo do celular"))
        return
    busca = item["busca"]
    # Qualquer link de música (mesmo no meio de texto de share)?
    try:
        link = await asyncio.wait_for(resolve_music_link(busca), timeout=30)
    except Exception as e:
        print(f"[link] resolve_music_link falhou pra {busca!r}: {e}",
              flush=True)
        link = None
    if not _music_still_current(item, gen):
        return
    if link:
        item["fonte_link"] = link["fonte"]
        item["nome_fallback"] = link["titulo"]
        item["fonte_direta"] = (link["fonte"] if link["fonte"] == "SoundCloud"
                                else "link")
        if link["titulo"]:
            item["display_titulo"] = link["titulo"]
        if link["metadata_only"]:
            if not link["titulo"]:
                await _announce(
                    item, f"Não consegui identificar essa música pelo link "
                          f"do {link['fonte']} 😅 Manda o nome dela que eu "
                          f"procuro na hora.")
                await _music_advance(guild, expected_gen=gen)
                return
            item["tocar_busca"] = link["titulo"]
            if link.get("tipo") in ("playlist", "album"):
                await _announce(
                    item, f"🎧 Do {link['fonte']}: **{link['titulo']}** "
                          f"({link['tipo']}). Vou tocar a faixa "
                          f"correspondente; a playlist inteira ainda não "
                          f"entra na fila.")
            else:
                await _announce(item, f"🎧 Do {link['fonte']}: "
                                      f"**{link['titulo']}**. "
                                      f"🔎 Procurando pra tocar...")
        else:
            item["tocar_busca"] = link["url"]
    else:
        item["tocar_busca"] = busca
        item["nome_fallback"] = None
        item["fonte_direta"] = "link"

    try:
        resultado = await asyncio.wait_for(
            asyncio.to_thread(extract_track, item["tocar_busca"], None,
                              item.get("nome_fallback"),
                              item.get("fonte_direta", "link")),
            timeout=SEARCH_TIMEOUT + 5)
    except asyncio.TimeoutError:
        print(f"[tocar] busca estourou {SEARCH_TIMEOUT + 5}s pra "
              f"{item['tocar_busca']!r}", flush=True)
        resultado = None
    except Exception as e:
        print(f"[tocar] erro inesperado buscando "
              f"{item['tocar_busca']!r}: {e}", flush=True)
        resultado = None
    if not _music_still_current(item, gen):
        return
    if not resultado:
        # Nada de erro cru no chat: só o recado amigável (detalhe no log).
        if link and not link["titulo"]:
            await _announce(item, "Não consegui identificar essa música "
                                  "pelo link 😅 Manda o nome dela que eu "
                                  "procuro na hora.")
        else:
            await _announce(item, "Eita, não consegui tocar essa agora 😅 "
                                  "Tenta outro nome ou outro link de música.")
        await _music_advance(guild, expected_gen=gen)
        return
    await _play_resultado(guild, item, gen, resultado)


async def do_tocar(guild, author, send, busca, text_channel=None, arquivo=None):
    busca = (busca or "").strip()
    arq, erro = _arquivo_info(arquivo)
    if erro:
        await send(erro)
        return
    if arq and not arq[0]:
        await send("Não consegui pegar esse arquivo 😅 Tenta anexar de novo.")
        return
    if not busca and not arq:
        await send("Manda o nome, qualquer link de música ou anexa um "
                   "arquivo do celular, tipo: `/tocar funk animado`, cola "
                   "um link, ou usa `/tocar` com o arquivo anexado.")
        return
    if arq:
        busca = arq[1]
    if on_cooldown(author.id):
        await send(f"Calma aí! Espera uns {COOLDOWN_SECONDS} segundinhos entre um comando e outro.")
        return
    _music_prune_disconnected(guild)
    voice_client = await ensure_voice(guild, author, send)
    if not voice_client:
        return
    item = {
        "busca": busca,
        "author": author,
        "author_name": getattr(author, "display_name", "alguém"),
        "send": send,
        "channel": text_channel,
        "title": None,
        "display_titulo": arq[1] if arq else None,
        "arquivo_url": arq[0] if arq else None,
        "fallback_pending": False,
    }
    # Tocando/resolvendo ou já tem fila? Enfileira (extração só na vez
    # dela, pra stream URL não expirar esperando). Senão toca já.
    async with _music["lock"]:
        if _music["current"] is not None or _music["queue"]:
            posicao = _music_enqueue(item)
            gen = None
        else:
            _music["current"] = item
            gen = _music_next_gen()
            posicao = 0
    if gen is None:
        if posicao is None:
            await send(f"Fila lotada, parceiro! Já tem {QUEUE_MAX} músicas "
                       f"esperando. Manda `/fila` pra ver ou `/pular` pra "
                       f"andar a fila.")
            return
        print(f"[fila] enfileirou {busca!r} na posição {posicao}", flush=True)
        await send(f"🎵 Entrou na fila (posição {posicao}): "
                   f"**{_short(busca)}** — manda `/fila` pra ver a fila "
                   f"e `/pular` pra pular a atual.")
        return
    item["via_send"] = True  # começou na hora: edita a msg do comando
    await send("📁 Tocando arquivo do celular..." if arq else "🔎 Procurando...")
    await _resolve_and_play(guild, item, gen)


async def do_fila(guild, send):
    _music_prune_disconnected(guild)
    current = _music["current"]
    fila = list(_music["queue"])
    if current is None and not fila:
        await send("Fila vazia, parceiro. Manda `/tocar <nome ou link>` "
                   "que eu boto pra tocar.")
        return
    linhas = []
    if current is not None:
        fonte = f" (via {current['fonte']})" if current.get("fonte") else ""
        linhas.append(f"▶️ **Tocando agora:** {_music_title(current)}{fonte} "
                      f"— pedido por {current.get('author_name', 'alguém')}")
    else:
        linhas.append("▶️ **Tocando agora:** nada")
    if fila:
        linhas.append(f"🎵 **Na fila ({len(fila)}):**")
        for i, item in enumerate(fila, 1):
            linhas.append(f"{i}. {_music_title(item)} "
                          f"— pedido por {item.get('author_name', 'alguém')}")
    else:
        linhas.append("🎵 **Na fila:** nada esperando")
    linhas.append("Manda `/pular` pra próxima ou `/parar` pra parar tudo.")
    await send("\n".join(linhas))


async def do_pular(guild, author, send, text_channel=None):
    _music_prune_disconnected(guild)
    async with _music["lock"]:
        current = _music["current"]
        if current is None and not _music["queue"]:
            item, gen = None, None
        else:
            item = _music_pop_next()
            _music["current"] = item
            gen = _music_next_gen()
    if current is None and item is None:
        await send("Não tá tocando nada pra pular, parceiro. "
                   "Manda `/tocar <nome ou link>` primeiro.")
        return
    vc = guild.voice_client
    if vc and vc.is_connected() and vc.is_playing():
        _stop_playing(vc)
    pulada = _music_title(current) if current else "faixa atual"
    print(f"[fila] pular: {pulada!r} -> "
          f"{item['busca']!r}" if item else f"[fila] pular: {pulada!r} -> fim",
          flush=True)
    if item is None:
        await send(f"⏭️ Pulei **{pulada}**. Fila acabou.")
        return
    await send(f"⏭️ Pulei **{pulada}**. Próxima: **{_music_title(item)}**")
    await _resolve_and_play(guild, item, gen)


async def do_parar(guild, send):
    voice_client = guild.voice_client
    tocando = bool(voice_client and voice_client.is_playing())
    tinha_atual, n_fila = _music_clear()
    if tocando:
        _stop_playing(voice_client)
    if tocando or tinha_atual or n_fila:
        extra = f" e limpei a fila ({n_fila} esperando)" if n_fila else ""
        await send(f"Parei!{extra}")
    else:
        await send("Não tá tocando nada agora.")


AJUDA_TEXTOS = {
    "pt": (
        "**ZGY VOZ — só música na call** 🎵 (barra `/` ou `!`, tanto faz)\n"
        "`/call` — entro na tua call (ou no canal 🎧-MUSIC)\n"
        "`/tocar <nome, link ou arquivo>` — toco música: nome, qualquer link ou arquivo do celular (anexa o áudio/vídeo no comando). "
        "Se já tiver tocando, entra na fila\n"
        "`/fila` — mostro o que tá tocando e a fila\n"
        "`/pular` — pulo pra próxima da fila\n"
        "`/parar` — paro a música e limpo a fila\n"
        "`/ajuda` — mostro esta ajuda\n"
        "🌐 Aperta um botão aqui embaixo pra trocar o idioma."
    ),
    "en": (
        "**ZGY VOZ — music only in the call** 🎵 (slash `/` or `!`, either works)\n"
        "`/call` — I join your call (or the 🎧-MUSIC channel)\n"
        "`/tocar <name, link or file>` — I play music: a name, any link, or a file from your phone (attach the audio/video). "
        "If something is already playing, it goes to the queue\n"
        "`/fila` — I show what's playing and the queue\n"
        "`/pular` — I skip to the next song in the queue\n"
        "`/parar` — I stop the music and clear the queue\n"
        "`/ajuda` — I show this help\n"
        "🌐 Press a button below to change the language."
    ),
    "es": (
        "**ZGY VOZ — solo música en la llamada** 🎵 (barra `/` o `!`, da igual)\n"
        "`/call` — entro en tu llamada (o en el canal 🎧-MUSIC)\n"
        "`/tocar <nombre, enlace o archivo>` — pongo música: un nombre, cualquier enlace o un archivo del celular (adjunta el audio/video). "
        "Si ya está sonando algo, entra en la cola\n"
        "`/fila` — muestro lo que está sonando y la cola\n"
        "`/pular` — salto a la siguiente canción de la cola\n"
        "`/parar` — paro la música y limpio la cola\n"
        "`/ajuda` — muestro esta ayuda\n"
        "🌐 Toca un botón de abajo para cambiar el idioma."
    ),
}

AJUDA_TEXTO = AJUDA_TEXTOS["pt"]


class AjudaView(discord.ui.View):
    """Botões 🇧🇷/🇺🇸/🇪🇸 da ajuda: trocam o idioma da própria mensagem."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _trocar(self, interaction: discord.Interaction, idioma: str):
        await interaction.response.edit_message(
            content=AJUDA_TEXTOS[idioma], view=AjudaView())

    @discord.ui.button(label="Português", emoji="🇧🇷",
                       style=discord.ButtonStyle.success,
                       custom_id="zgy_ajuda_pt")
    async def btn_pt(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        await self._trocar(interaction, "pt")

    @discord.ui.button(label="English", emoji="🇺🇸",
                       style=discord.ButtonStyle.primary,
                       custom_id="zgy_ajuda_en")
    async def btn_en(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        await self._trocar(interaction, "en")

    @discord.ui.button(label="Español", emoji="🇪🇸",
                       style=discord.ButtonStyle.danger,
                       custom_id="zgy_ajuda_es")
    async def btn_es(self, interaction: discord.Interaction,
                     button: discord.ui.Button):
        await self._trocar(interaction, "es")


def _ok(guild):
    return guild is not None and guild.id == GUILD_ID


# ---------------------------------------------------------------------------
# Comandos com prefixo !
# ---------------------------------------------------------------------------
@bot.event
async def on_guild_join(guild):
    # Bot privado da ZGY HUB: ninguém adiciona em outro servidor.
    # Se tentarem, ele sai na hora.
    if guild.id != GUILD_ID:
        print(f"[privado] adicionado em servidor estranho {guild.name} "
              f"({guild.id}) — saindo na hora", flush=True)
        try:
            await guild.leave()
        except Exception as e:
            print(f"[privado] não consegui sair de {guild.name}: {e}", flush=True)


@bot.event
async def on_ready():
    print(f"ZGY VOZ online como {bot.user} (id {bot.user.id})", flush=True)
    _log_audio_env()
    # Status: Ouvindo 𝘔𝘜𝘚𝘐𝘊 - 𝘗𝘙𝘌𝘔𝘐𝘜𝘔
    try:
        await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="𝘔𝘜𝘚𝘐𝘊 - 𝘗𝘙𝘌𝘔𝘐𝘜𝘔"),
                                  status=discord.Status.online)
    except Exception as e:
        print(f"[status] não consegui setar presença: {e}", flush=True)
    # Varredura: se estiver em qualquer servidor que não seja a ZGY HUB, sai.
    for guild in list(bot.guilds):
        if guild.id != GUILD_ID:
            print(f"[privado] estava em servidor estranho {guild.name} "
                  f"({guild.id}) — saindo", flush=True)
            try:
                await guild.leave()
            except Exception as e:
                print(f"[privado] não consegui sair de {guild.name}: {e}", flush=True)
    # Casa do bot é a call 🎧-MUSIC: ao ligar/religar, entra e fica lá.
    try:
        guild = bot.get_guild(GUILD_ID)
        channel = bot.get_channel(VOICE_CHANNEL_ID)
        if guild and channel and not (guild.voice_client and guild.voice_client.is_connected()):
            await _connect_voice(guild, channel)
            print(f"[call] entrei na casa: {channel.name}", flush=True)
    except Exception as e:
        print(f"[call] não consegui entrar na MUSIC ao ligar: {e}", flush=True)


@bot.command(name="call")
async def call_cmd(ctx):
    if _ok(ctx.guild):
        await do_call(ctx.guild, ctx.author, ctx.send)


@bot.command(name="tocar")
async def tocar_cmd(ctx, *, busca: str = ""):
    if _ok(ctx.guild):
        arquivo = ctx.message.attachments[0] if ctx.message.attachments else None
        await do_tocar(ctx.guild, ctx.author, ctx.send, busca, ctx.channel,
                       arquivo=arquivo)


@bot.command(name="fila")
async def fila_cmd(ctx):
    if _ok(ctx.guild):
        await do_fila(ctx.guild, ctx.send)


@bot.command(name="pular")
async def pular_cmd(ctx):
    if _ok(ctx.guild):
        await do_pular(ctx.guild, ctx.author, ctx.send, ctx.channel)






@bot.command(name="parar")
async def parar_cmd(ctx):
    if _ok(ctx.guild):
        await do_parar(ctx.guild, ctx.send)




@bot.command(name="ajuda")
async def ajuda_cmd(ctx):
    if _ok(ctx.guild):
        await ctx.send(AJUDA_TEXTO, view=AjudaView())


# ---------------------------------------------------------------------------
# Slash commands /
# ---------------------------------------------------------------------------
def _slash_send(interaction):
    async def send(msg):
        if interaction.response.is_done():
            await interaction.followup.send(msg)
        else:
            await interaction.response.send_message(msg)
    return send


def _slash_edit_send(interaction):
    """Primeira mensagem vira a resposta; as seguintes editam ela.

    Assim o "🔎 Procurando..." aparece na hora e depois vira
    "Tocando agora" ou o erro amigável, sem ficar só no "carregando".
    """
    state = {"msg": None}

    async def send(msg):
        if state["msg"] is None:
            if interaction.response.is_done():
                state["msg"] = await interaction.followup.send(msg, wait=True)
            else:
                await interaction.response.send_message(msg)
                state["msg"] = await interaction.original_response()
        else:
            await state["msg"].edit(content=msg)
    return send


async def _safe_defer(interaction):
    """Defer que não explode se a interação já expirou (10062)."""
    try:
        await interaction.response.defer()
        return True
    except discord.NotFound:
        print(f"[slash] interação expirada (10062) em "
              f"/{interaction.command.name if interaction.command else '?'}; ignorando",
              flush=True)
        return False
    except Exception as e:
        print(f"[slash] defer falhou: {e}", flush=True)
        return False


async def _slash_guard(interaction, coro):
    """Toda interação slash sempre recebe resposta final, mesmo em exceção."""
    try:
        await coro
    except discord.NotFound:
        print(f"[slash] interação expirada (10062) em "
              f"/{interaction.command.name if interaction.command else '?'}; ignorando",
              flush=True)
    except Exception as e:
        print(f"[slash] erro em /{interaction.command.name if interaction.command else '?'}: {e}", flush=True)
        try:
            await _slash_send(interaction)("Eita, deu um erro aqui 😅 Tenta de novo.")
        except Exception:
            pass


@bot.tree.command(name="call", description="Entra na tua call (ou no canal 🎧-MUSIC)", guild=GUILD)
async def call_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_call(interaction.guild, interaction.user, _slash_send(interaction)))


@bot.tree.command(name="tocar", description="Toca música: nome, link ou arquivo do celular (entra na fila se já tiver tocando)", guild=GUILD)
@app_commands.describe(busca="Nome da música ou qualquer link (opcional se anexar arquivo)",
                       arquivo="Arquivo de música do celular (mp3, wav, ogg, m4a, flac, mp4...)")
async def tocar_slash(interaction: discord.Interaction, busca: str = "",
                      arquivo: discord.Attachment = None):
    if not await _safe_defer(interaction):
        return
    await _slash_guard(interaction, do_tocar(interaction.guild, interaction.user, _slash_edit_send(interaction), busca, interaction.channel, arquivo=arquivo))


@bot.tree.command(name="fila", description="Mostra o que tá tocando e a fila de músicas", guild=GUILD)
async def fila_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_fila(interaction.guild, _slash_send(interaction)))


@bot.tree.command(name="pular", description="Pula pra próxima música da fila", guild=GUILD)
async def pular_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_pular(interaction.guild, interaction.user, _slash_send(interaction), interaction.channel))


@bot.tree.command(name="parar", description="Para a música e limpa a fila", guild=GUILD)
async def parar_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_parar(interaction.guild, _slash_send(interaction)))


@bot.tree.command(name="ajuda", description="Lista os comandos de música (botões 🇧🇷/🇺🇸/🇪🇸 trocam o idioma)", guild=GUILD)
async def ajuda_slash(interaction: discord.Interaction):
    await interaction.response.send_message(AJUDA_TEXTO, view=AjudaView())



def main():
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        print(
            "ERRO: variável DISCORD_TOKEN não encontrada.\n"
            "No Railway: aba Variables do serviço, cria DISCORD_TOKEN com o token do bot.\n"
            "No PC: define a variável antes de rodar (veja o README).",
            file=sys.stderr,
        )
        sys.exit(1)
    bot.run(token)


if __name__ == "__main__":
    main()
