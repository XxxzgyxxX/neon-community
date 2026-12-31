#!/usr/bin/env python3
"""ZGY VOZ - segundo bot da ZGY HUB, só de voz.

Entra na call, fala texto em português (TTS), toca música e conversa
como o My Brother (malandro leve, sem xingar a galera).

Comandos (barra / e prefixo ! funcionam igual):
    /call  !call              entra na call de quem chamou (ou canal ZGY HUB)
    /saircall  !saircall      sai da call
    /falar  !falar <texto>    fala o texto na call (português)
    /tocar  !tocar <busca>    toca música: nome ou QUALQUER link de música
                              (Spotify, YouTube/YouTube Music, SoundCloud,
                              Deezer, Apple Music, Tidal, Amazon Music ou
                              outro link que o yt-dlp saiba ler). Se já tiver
                              música tocando, entra na fila.
    /fila  !fila              mostra o que tá tocando e a fila
    /pular  !pular            pula pra próxima da fila
    /conversar  !conversar <texto>  conversa com o My Brother (texto + voz na call)
    /automatico !automatico   liga/desliga a escuta automática (só o ZGY):
                              ouve quem fala na call e responde sozinho
    /parar  !parar            para o que estiver tocando/falando e limpa a fila
    /ajuda-voz  !ajuda-voz    lista os comandos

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
    OPENAI_API_KEY  chave da OpenAI pro /conversar pensar de verdade (opcional;
                    sem ela, responde com frases prontas)
    OPENAI_MODEL    modelo da OpenAI (opcional, padrão gpt-4o-mini)
    OPENAI_TTS_VOICE  voz do TTS da OpenAI (opcional, padrão shimmer)
    OPENAI_TTS_MODEL  modelo do TTS (opcional, padrão gpt-4o-mini-tts)
"""

import asyncio
from collections import deque
import html as html_lib
import importlib.metadata
import io
import ipaddress
import platform
import socket
import threading
import unicodedata
import uuid
import wave
import ctypes.util
import glob
import json
import os
import random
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

try:
    from discord.ext import voice_recv
except Exception:  # sem a lib, o resto do bot funciona; só o /automatico não
    voice_recv = None

# Escuta + DAVE: o discord.py 2.7 só ENVIA com DAVE; receber é da lib
# voice-recv (alpha, sem DAVE): ela abre o envelope externo (NaCl) e
# entrega o frame ainda criptografado DAVE pro decoder opus ->
# "corrupted stream" em tudo e o /automatico fica surdo. Correção
# (mesma do PR imayhaveborkedit/discord-ext-voice-recv#54): antes de
# decodificar, descriptografa com a sessão DAVE que o discord.py já
# mantém pra enviar: dave_session.decrypt(user_id, MediaType.audio, data).
# Pacote ruim vira silêncio de 20ms (não derruba o PacketRouter).
_auto_stats = {
    "pacotes": 0, "dave_ok": 0, "dave_fail": 0, "opus_skip": 0,
    "pcm_frames": 0, "ultimo_usuario": None, "ultima_fala_em": None,
    "ultima_transcricao": None, "ultimo_erro": None,
}
if voice_recv is not None:
    try:
        import davey as _davey
        from discord.ext.voice_recv import opus as _vr_opus
        try:
            from discord.ext.voice_recv.rtp import OPUS_SILENCE as _OPUS_SILENCE
        except Exception:
            _OPUS_SILENCE = b"\xf8\xff\xfe"
        _orig_decode_packet = _vr_opus.PacketDecoder._decode_packet

        def _decode_packet_dave(self, packet):
            _auto_stats["pacotes"] += 1
            data = getattr(packet, "decrypted_data", None)
            if data and len(data) > 3:
                try:
                    vc = self.sink.voice_client
                    conn = vc._connection
                    session = getattr(conn, "dave_session", None)
                    proto = getattr(conn, "dave_protocol_version", 0) or 0
                    if session is not None and proto > 0:
                        user_id = (getattr(self, "_cached_id", None)
                                   or vc._get_id_from_ssrc(self.ssrc))
                        if not user_id:
                            raise LookupError(f"sem user pro ssrc {self.ssrc}")
                        packet.decrypted_data = session.decrypt(
                            int(user_id), _davey.MediaType.audio, bytes(data))
                        _auto_stats["dave_ok"] += 1
                except Exception as e:
                    _auto_stats["dave_fail"] += 1
                    _auto_stats["ultimo_erro"] = f"DAVE decrypt: {type(e).__name__}: {e}"
                    if _auto_stats["dave_fail"] == 1 or _auto_stats["dave_fail"] % 50 == 0:
                        print(f"[automatico] DAVE decrypt falhou "
                              f"(total={_auto_stats['dave_fail']}): {e!r}", flush=True)
                    packet.decrypted_data = _OPUS_SILENCE
            try:
                return _orig_decode_packet(self, packet)
            except Exception as e:  # discord.opus.OpusError e afins
                _auto_stats["opus_skip"] += 1
                _auto_stats["ultimo_erro"] = f"opus: {type(e).__name__}: {e}"
                if _auto_stats["opus_skip"] == 1 or _auto_stats["opus_skip"] % 50 == 0:
                    print(f"[automatico] pacote opus pulado "
                          f"(total={_auto_stats['opus_skip']}): {type(e).__name__}: {e}",
                          flush=True)
                try:
                    self._decoder = discord.opus.Decoder()
                except Exception:
                    pass
                return packet, b"\x00" * 3840  # 20ms de silêncio 48kHz estéreo

        _vr_opus.PacketDecoder._decode_packet = _decode_packet_dave
        print("[automatico] DAVE decrypt na escuta ativo (dave_session.decrypt "
              "antes do opus)", flush=True)
    except Exception as e:
        print(f"[automatico] não consegui aplicar DAVE decrypt: {e}", flush=True)

# ---------------------------------------------------------------------------
# Configuração da ZGY HUB
# ---------------------------------------------------------------------------
GUILD_ID = 1557609252749705236          # ZGY HUB - COMMUNITY
VOICE_CHANNEL_ID = 1557966045774352414  # canal de voz ZGY HUB
OWNER_ID = 1493316170437099551          # ZGY (snyc.lua)
TRUSTED_BOT_ID = 1585327735155331215    # bot principal ZGY HUB (testes do Muse)
SCRIPT_CHANNEL_ID = 1560106096012558356  # canal de scripts do servidor

MAX_FALAR_CHARS = 200        # tamanho máximo do texto do falar
MAX_CONVERSAR_CHARS = 300    # tamanho máximo da pergunta do conversar
COOLDOWN_SECONDS = 10        # espera entre falar/tocar da mesma pessoa
CONVERSAR_COOLDOWN = 15      # espera entre conversar da mesma pessoa
AUTO_COOLDOWN = 18           # espera mínima entre respostas automáticas
AUTO_SILENCE = 1.0           # segundos de silêncio pra fechar uma fala
AUTO_MIN_SECONDS = 1.0       # ignora fala mais curta que isso
AUTO_MAX_SECONDS = 15        # teto de duração de uma fala (custo!)

GUILD = discord.Object(id=GUILD_ID)

intents = discord.Intents.default()
intents.message_content = True   # pra enxergar os comandos (!call etc.)
intents.voice_states = True      # pra saber em qual call a pessoa está


class ZgyVozBot(commands.Bot):
    async def process_commands(self, message):
        # Bots são ignorados, EXCETO o bot principal ZGY HUB: é ele que o
        # Muse usa pra testar (!call/!tocar/!falar) postando no chat.
        # O /automatico continua só do dono humano (checagem no do_automatico).
        if message.author.bot and message.author.id != TRUSTED_BOT_ID:
            return
        ctx = await self.get_context(message)
        await self.invoke(ctx)

    async def setup_hook(self):
        # Sincroniza os slash commands só nesta guild (aparece na hora,
        # sem esperar a sincronização global do Discord).
        try:
            synced = await self.tree.sync(guild=GUILD)
            print(f"Slash commands sincronizados: {[c.name for c in synced]}", flush=True)
        except Exception as e:
            print(f"Não consegui sincronizar slash commands ({e}). "
                  "Confere se o bot foi adicionado com o scope applications.commands.", flush=True)


bot = ZgyVozBot(command_prefix="!", intents=intents, help_command=None)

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
        "voice-recv": _pkg_version("discord-ext-voice-recv"),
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


def _log_audio_env():
    _log_versions()
    print(f"[audio] ffmpeg={FFMPEG} existe={shutil.which('ffmpeg') is not None} "
          f"encoder_libopus={_ffmpeg_has_libopus()}", flush=True)
    _ensure_opus()
    print(f"[audio] opus carregado={discord.opus.is_loaded()} "
          f"fonte={'FFmpegPCMAudio' if discord.opus.is_loaded() else 'FFmpegOpusAudio'}",
          flush=True)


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
    if options:
        kwargs["options"] = options
    if _ensure_opus():
        audio = discord.FFmpegPCMAudio(source, **kwargs)
        kind = "FFmpegPCMAudio+libopus"
    else:
        audio = discord.FFmpegOpusAudio(source, **kwargs)
        kind = "FFmpegOpusAudio"
    started = time.monotonic()
    print(f"[{label}] play via {kind}", flush=True)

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

    voice_client.play(audio, after=_after)


_last_use = {}        # user_id -> timestamp do último falar/tocar
_last_conversar = {}  # user_id -> timestamp do último conversar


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
# Fila de músicas (só música; falar/conversar/automatico não entram nela)
# ---------------------------------------------------------------------------
# Um servidor só, então um estado global basta. "current" é a faixa sendo
# resolvida ou tocando; "gen" invalida callbacks velhos (parar/pular/
# sair da call) pra fila nunca avançar duas vezes nem atropelar o TTS.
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
# Voz: entrar na call e falar (TTS)
# ---------------------------------------------------------------------------

async def _unmute(guild, vc):
    """Loga o estado REAL; só mexe se estiver mutado de verdade.

    Antes chamava guild.change_voice_state() em TODA entrada/comando:
    isso reenvia o opcode 4 e pode renegociar a sessão de voz/DAVE no
    meio do caminho. O connect já vai com self_mute=False, então só
    corrigimos se o estado real mostrar mute.
    """
    st0 = guild.me.voice if guild and guild.me else None
    if st0 is not None and (getattr(st0, "self_mute", False)
                            or getattr(st0, "self_deaf", False)):
        try:
            await guild.change_voice_state(
                channel=vc.channel, self_mute=False, self_deaf=False)
            print("[call] estava self_mute/self_deaf; corrigi", flush=True)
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

def _is_recv_client(vc):
    return (voice_recv is not None
            and isinstance(vc, voice_recv.VoiceRecvClient))


def _client_name(vc):
    return "VoiceRecvClient(escuta)" if _is_recv_client(vc) else "VoiceClient(comum)"


async def _connect_voice(guild, channel, recv=False):
    """Conecta com o cliente certo e loga qual foi.

    PADRÃO = VoiceClient comum do discord.py (>=2.7, com DAVE): é ele que
    ENVIA áudio (tocar/falar/conversar). O VoiceRecvClient (alpha, gateway
    antigo sem DAVE) só entra quando o /automatico liga a escuta — usado
    sempre, ele quebrava o envio: play() ok, mas silêncio na call.
    """
    # self_deaf=False explícito: surdo o Discord nem manda áudio pra escuta.
    kwargs = {"timeout": 15.0, "self_mute": False, "self_deaf": False}
    if recv:
        kwargs["cls"] = voice_recv.VoiceRecvClient
    vc = await channel.connect(**kwargs)
    print(f"[call] entrei em {channel.name} cliente={_client_name(vc)} "
          f"conectado={vc.is_connected()}", flush=True)
    await _unmute(guild, vc)
    return vc


async def ensure_voice(guild, author, send, recv=False):
    """Garante que o bot está numa call com o cliente certo.

    recv=False (padrão): VoiceClient comum, pra tocar/falar/conversar.
    recv=True: VoiceRecvClient, só pro /automatico escutar.
    Se já estiver conectado com o cliente errado, reconecta trocando —
    exceto: com o automático LIGADO, tocar/falar usam o cliente de
    escuta mesmo (não derruba a escuta no meio).
    """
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
                await voice_client.move_to(author_channel)
                print(f"[call] mudei pra call de quem chamou: {author_channel.name}",
                      flush=True)
            except Exception as e:
                print(f"[call] não consegui mudar de canal: {e}", flush=True)
                await send("Não consegui entrar na tua call 😅 Confere se tenho "
                           "permissão de Ver, Conectar e Falar nesse canal.")
                return None
        auto_on = bool(globals().get("_auto", {}).get("enabled"))
        if _is_recv_client(voice_client) == bool(recv) or (auto_on and not recv):
            print(f"[call] já na call cliente={_client_name(voice_client)} "
                  f"automatico={'ligado' if auto_on else 'desligado'}", flush=True)
            await _unmute(guild, voice_client)
            return voice_client
        # Cliente errado: troca reconectando no canal de quem chamou
        # (ou no canal atual, se quem chamou não estiver numa call).
        channel = author_channel or voice_client.channel
        print(f"[call] trocando cliente {_client_name(voice_client)} -> "
              f"{'VoiceRecvClient(escuta)' if recv else 'VoiceClient(comum)'}",
              flush=True)
        try:
            await voice_client.disconnect()
        except Exception:
            pass
        await asyncio.sleep(1)
        try:
            return await _connect_voice(guild, channel, recv=recv)
        except Exception as e:
            print(f"[call] troca de cliente falhou: {e}", flush=True)
            await send("Não consegui reconectar na call 😅 Tenta `/saircall` e chama de novo.")
            return None

    channel = None
    if getattr(author, "voice", None) and author.voice.channel:
        channel = author.voice.channel
    else:
        channel = bot.get_channel(VOICE_CHANNEL_ID)

    if channel is None:
        await send("Não achei um canal de voz pra entrar. Entra numa call e chama de novo!")
        return None

    try:
        return await _connect_voice(guild, channel, recv=recv)
    except discord.ClientException:
        return guild.voice_client
    except Exception as e:
        print(f"[call] não consegui entrar na call: {e}", flush=True)
        await send("Não consegui entrar na call 😅 Confere se tenho permissão de Conectar e Falar.")
        return None


def _stop_playing(voice_client):
    stop = getattr(voice_client, "stop_playing", None) or voice_client.stop
    stop()


TTS_INSTRUCTIONS = (
    "Fale em português brasileiro com voz feminina jovem, aguda, fofinha e "
    "sapeca, estilo personagem de anime japonês falando português. Ritmo "
    "ágil e animado, frases com energia, sem soar robô."
)


def _openai_tts(texto, path):
    """Gera o áudio com o TTS da OpenAI (aproximação da voz de anime)."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    payload = json.dumps({
        "model": os.environ.get("OPENAI_TTS_MODEL", "").strip() or "gpt-4o-mini-tts",
        "voice": os.environ.get("OPENAI_TTS_VOICE", "").strip() or "shimmer",
        "input": texto,
        "instructions": TTS_INSTRUCTIONS,
        "response_format": "mp3",
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/speech",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        audio = resp.read()
    if not audio:
        raise RuntimeError("TTS da OpenAI retornou vazio")
    with open(path, "wb") as f:
        f.write(audio)


_openai_key_invalid = False  # 401 da OpenAI: chave do Railway inválida


async def speak(voice_client, texto):
    """Fala o texto na call. TTS da OpenAI (voz anime) com fallback gTTS.

    Nunca atropela a fila de música: se tem faixa resolvendo/tocando,
    desiste da voz (quem chamou já mandou o texto no chat, no conversar/
    automatico; o /falar avisa antes). E a música, por sua vez, espera o
    TTS terminar antes de começar (ver _play_resultado).
    """
    if _music["current"] is not None:
        print("[falar] música na fila/tocando; não vou atropelar com TTS",
              flush=True)
        return False
    tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
    tmp.close()
    gerou = False
    if os.environ.get("OPENAI_API_KEY", "").strip():
        try:
            await asyncio.to_thread(_openai_tts, texto, tmp.name)
            gerou = True
        except Exception as e:
            global _openai_key_invalid
            if "401" in str(e) or "Unauthorized" in str(e):
                _openai_key_invalid = True
                print("[falar] TTS OpenAI 401: OPENAI_API_KEY do Railway está "
                      "INVÁLIDA (confere a variável lá). Caindo pro gTTS.", flush=True)
            else:
                print(f"[falar] TTS OpenAI falhou ({e}), caindo pro gTTS", flush=True)
    if not gerou:
        try:
            from gtts import gTTS

            await asyncio.to_thread(lambda: gTTS(texto, lang="pt").save(tmp.name))
        except Exception:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
            return False

    def cleanup():
        try:
            os.unlink(tmp.name)
        except OSError:
            pass

    try:
        if voice_client.is_playing():
            _stop_playing(voice_client)
        _play_with_log(voice_client, "falar", tmp.name, cleanup=cleanup)
    except Exception as e:
        print(f"[falar] falha ao tocar: {type(e).__name__}: {e}", flush=True)
        cleanup()
        return False
    return True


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
# Conversar: IA via OpenAI (se houver chave) ou frases prontas
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = (
    "Você é o My Brother, assistente da ZGY HUB no Discord. Fale português "
    "brasileiro, jeito malandro leve e bem-humorado, frases curtas (2 ou 3), "
    "sem palavrão pesado e sem xingar ninguém da galera. Ajude com banner, "
    "painel Luau e dúvidas do servidor. Se pedirem script ou executor, não "
    f"entregue código nem link: aponte o canal <#{SCRIPT_CHANNEL_ID}> do "
    "servidor. Não invente preço fechado; preço é a confirmar com o ZGY."
)

FRASES_PRONTAS = [
    "E aí, parceiro! Tô na área, mas meu cérebro de IA ainda não foi ligado. Fala com o ZGY pra me dar a chave que eu converso de verdade!",
    "Salve, salve! Por enquanto só sei soltar frase pronta, mas já já eu penso sozinho. Manda um /tocar aí pra animar a call!",
    "Opa! Cheguei, mas tô no modo papagaio ainda. Quando ligarem minha IA, a gente troca ideia de verdade, fechou?",
    "Fala comigo! Hoje eu respondo no automático, mas a vibe da ZGY HUB tá garantida. Quer música? Manda /tocar com o nome ou link do Spotify!",
]


def _openai_reply(pergunta, nome):
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    model = os.environ.get("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"{nome} disse: {pergunta}"},
        ],
        "max_tokens": 180,
        "temperature": 0.8,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"].strip()


async def conversar_reply(pergunta, nome):
    """Retorna (resposta, usou_ia)."""
    if not os.environ.get("OPENAI_API_KEY", "").strip():
        return random.choice(FRASES_PRONTAS), False
    try:
        resposta = await asyncio.to_thread(_openai_reply, pergunta, nome)
        if resposta:
            return resposta[:600], True
    except Exception as e:
        global _openai_key_invalid
        if "401" in str(e) or "Unauthorized" in str(e):
            _openai_key_invalid = True
            print("[conversar] OpenAI 401: OPENAI_API_KEY do Railway está INVÁLIDA.", flush=True)
        else:
            print(f"Erro na OpenAI: {e}", flush=True)
    return random.choice(FRASES_PRONTAS), False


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
        "format": "bestaudio/best",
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
        info = entries[0]
    if not info.get("url"):
        return None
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
            info = _ydl_extract(f"scsearch3:{nome}")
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
                 ("YouTube", lambda: _try_youtube(f"ytsearch1:{nome}")
                  if nome else None),
                 ("SoundCloud", _try_soundcloud)]
    else:
        steps = [("YouTube", lambda: _try_youtube(f"ytsearch1:{nome}")),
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
async def do_call(guild, author, send):
    voice_client = await ensure_voice(guild, author, send)
    if voice_client:
        await send(f"Cheguei! Tô na call **{voice_client.channel.name}**. "
                   "Manda `/falar oi`, `/tocar` uma música ou `/conversar` comigo.")


async def do_saircall(guild, send):
    if _auto["enabled"]:
        _auto_disable()
    _music_clear()  # sai da call = fila morre junto
    voice_client = guild.voice_client
    if voice_client and voice_client.is_connected():
        await voice_client.disconnect()
        await send("Saí da call. Quando quiser, chama com `/call`.")
    else:
        await send("Eu nem tô em call agora.")


async def do_falar(guild, author, send, texto):
    texto = (texto or "").strip()
    if not texto:
        await send("Manda o texto junto, tipo: `/falar e aí galera`")
        return
    if len(texto) > MAX_FALAR_CHARS:
        await send(f"Texto muito grande! No máximo {MAX_FALAR_CHARS} letras.")
        return
    if on_cooldown(author.id):
        await send(f"Calma aí! Espera uns {COOLDOWN_SECONDS} segundinhos entre um comando e outro.")
        return
    voice_client = await ensure_voice(guild, author, send)
    if not voice_client:
        return
    if voice_client.is_playing() or _music["current"] is not None:
        await send("Tô falando/tocando agora, espera acabar ou manda "
                   "`/pular`/`/parar` se for música.")
        return
    if not await speak(voice_client, texto):
        await send("Não consegui gerar a voz agora, tenta de novo.")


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
    # Espera TTS/fala terminar: música não atropela quem tá falando,
    # e o TTS não começa com música na fila (ver speak()).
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
    """Resolve link/nome, extrai e toca. Falha avisa e avança a fila."""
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


async def do_tocar(guild, author, send, busca, text_channel=None):
    busca = (busca or "").strip()
    if not busca:
        await send("Manda o nome ou qualquer link de música, tipo: "
                   "`/tocar funk animado` ou cola um link do Spotify, "
                   "YouTube, Deezer, Apple Music...")
        return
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
        "display_titulo": None,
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
    await send("🔎 Procurando...")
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


async def do_conversar(guild, author, send, texto):
    texto = (texto or "").strip()
    if not texto:
        await send("Fala comigo! Tipo: `/conversar e aí, qual a boa de hoje?`")
        return
    if len(texto) > MAX_CONVERSAR_CHARS:
        await send(f"Pergunta muito grande! No máximo {MAX_CONVERSAR_CHARS} letras.")
        return
    if _cooldown(_last_conversar, author.id, CONVERSAR_COOLDOWN):
        await send(f"Calma aí! Espera uns {CONVERSAR_COOLDOWN} segundinhos pra conversar de novo.")
        return

    resposta, usou_ia = await conversar_reply(texto, author.display_name)
    if usou_ia:
        aviso = ""
    elif _openai_key_invalid:
        aviso = ("\n_(modo frase pronta: a OPENAI_API_KEY que tá no Railway "
                 "está inválida — confere/troca ela nas Variables de lá)_")
    else:
        aviso = "\n_(modo frase pronta: falta a variável OPENAI_API_KEY no Railway pra eu pensar de verdade)_"
    await send(f"💬 {resposta}{aviso}")

    # Fala a resposta na call também, se der (sem atropelar música).
    voice_client = await ensure_voice(guild, author, send)
    if voice_client and not voice_client.is_playing():
        await speak(voice_client, resposta[:MAX_FALAR_CHARS])


# ---------------------------------------------------------------------------
# Automático: ouve a call, transcreve e responde sozinho (só o ZGY liga)
# ---------------------------------------------------------------------------
# Padrão DESLIGADO. Sem salve ao entrar e sem frase periódica: só responde
# quando alguém fala de verdade. Não responde enquanto toca música/fala
# (pra não se ouvir nem atropelar a música).
_auto = {
    "enabled": False,
    "text_channel": None,
    "buffers": {},       # user_id -> {"pcm": bytearray, "last": ts, "name": str}
    "lock": threading.Lock(),
    "last_reply": 0.0,
    "processing": False,
    "task": None,
}
PCM_BYTES_PER_SECOND = 48000 * 2 * 2  # 48kHz, estéreo, 16-bit


def _auto_on_audio(user, data):
    """Callback do sink (roda em thread da lib): só acumula PCM."""
    if not _auto["enabled"] or user is None or getattr(user, "bot", False):
        return
    guild = bot.get_guild(GUILD_ID)
    vc = guild.voice_client if guild else None
    if vc is None or vc.is_playing():
        return  # música/voz tocando: ignora (não se ouve, não interrompe)
    pcm = getattr(data, "pcm", None)
    if not pcm:
        return
    _auto_stats["pcm_frames"] += 1
    _auto_stats["ultimo_usuario"] = user.display_name
    _auto_stats["ultima_fala_em"] = time.strftime("%H:%M:%S")
    now = time.monotonic()
    with _auto["lock"]:
        buf = _auto["buffers"].setdefault(
            user.id, {"pcm": bytearray(), "last": now, "name": user.display_name})
        if len(buf["pcm"]) < AUTO_MAX_SECONDS * PCM_BYTES_PER_SECOND:
            buf["pcm"] += pcm
        buf["last"] = now
        buf["name"] = user.display_name


def _pcm_to_wav(pcm):
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        wav.writeframes(bytes(pcm))
    return out.getvalue()


def _transcribe(wav_bytes):
    """Transcreve via OpenAI (modelo barato, português). Retorna texto."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    model = os.environ.get("OPENAI_TRANSCRIBE_MODEL", "").strip() or "gpt-4o-mini-transcribe"
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("model", model), ("language", "pt")):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                 'name="file"; filename="fala.wav"\r\n'
                 "Content-Type: audio/wav\r\n\r\n".encode())
    parts.append(wav_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=b"".join(parts),
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return (data.get("text") or "").strip()


async def _auto_process(name, pcm):
    guild = bot.get_guild(GUILD_ID)
    vc = guild.voice_client if guild else None
    channel = _auto["text_channel"]
    try:
        texto = await asyncio.to_thread(_transcribe, _pcm_to_wav(pcm))
    except Exception as e:
        global _openai_key_invalid
        if getattr(e, "code", None) == 401:
            _openai_key_invalid = True
            _auto_stats["ultimo_erro"] = "transcrição 401: OPENAI_API_KEY inválida no Railway"
        else:
            _auto_stats["ultimo_erro"] = f"transcrição: {type(e).__name__}: {e}"
        print(f"[automatico] transcrição falhou: {e}", flush=True)
        if channel is not None and getattr(e, "code", None) == 401:
            try:
                await channel.send("🎙️ Ouvi a fala, mas a chave da OpenAI no "
                                   "Railway tá **inválida (401)** — sem chave "
                                   "válida eu não transcrevo. Troca a "
                                   "`OPENAI_API_KEY` nas Variables (direto lá, "
                                   "nunca no chat).")
            except Exception:
                pass
        return
    if len(texto) < 3:
        return
    _auto_stats["ultima_transcricao"] = f"{name}: {texto[:120]}"
    print(f"[automatico] {name}: {texto!r}", flush=True)
    resposta, _usou_ia = await conversar_reply(texto[:MAX_CONVERSAR_CHARS], name)
    _auto["last_reply"] = time.monotonic()
    if channel is not None:
        try:
            await channel.send(f"🎙️ **{name}** falou: “{texto[:300]}”\n💬 {resposta}")
        except Exception as e:
            print(f"[automatico] não postei no chat: {e}", flush=True)
    if vc is not None and vc.is_connected() and not vc.is_playing():
        await speak(vc, resposta[:MAX_FALAR_CHARS])


async def _auto_checker():
    """Fecha falas após ~1s de silêncio e processa uma por vez."""
    while _auto["enabled"]:
        await asyncio.sleep(0.3)
        if _auto["processing"]:
            continue
        now = time.monotonic()
        ready = None
        with _auto["lock"]:
            for uid, buf in list(_auto["buffers"].items()):
                dur = len(buf["pcm"]) / PCM_BYTES_PER_SECOND
                if now - buf["last"] >= AUTO_SILENCE or dur >= AUTO_MAX_SECONDS:
                    del _auto["buffers"][uid]
                    if dur >= AUTO_MIN_SECONDS and ready is None:
                        ready = (buf["name"], bytes(buf["pcm"]))
        if ready is None:
            continue
        if now - _auto["last_reply"] < AUTO_COOLDOWN:
            continue  # anti-spam/custo: descarta fala no cooldown
        guild = bot.get_guild(GUILD_ID)
        vc = guild.voice_client if guild else None
        if vc is None or vc.is_playing():
            continue
        _auto["processing"] = True
        try:
            await _auto_process(*ready)
        finally:
            _auto["processing"] = False


def _auto_disable():
    _auto["enabled"] = False
    with _auto["lock"]:
        _auto["buffers"].clear()
    task = _auto["task"]
    if task is not None and not task.done():
        task.cancel()
    _auto["task"] = None
    guild = bot.get_guild(GUILD_ID)
    vc = guild.voice_client if guild else None
    if vc is not None and hasattr(vc, "stop_listening"):
        try:
            vc.stop_listening()
        except Exception:
            pass


async def do_automatico(guild, author, send, text_channel):
    if author.id != OWNER_ID:
        await send("Só o ZGY liga/desliga o modo automático, parceiro. 😎")
        return
    if _auto["enabled"]:
        _auto_disable()
        # Volta pro VoiceClient comum: o de escuta quebra o envio de áudio.
        vc_atual = guild.voice_client if guild else None
        if vc_atual is not None and vc_atual.is_connected() and _is_recv_client(vc_atual):
            await ensure_voice(guild, author, send, recv=False)
        await send("🔇 Modo automático **desligado**. Parei de ouvir a call.")
        return
    if voice_recv is None:
        await send("A biblioteca de escuta não carregou no servidor 😅 "
                   "Confere o log do Railway.")
        return
    if not os.environ.get("OPENAI_API_KEY", "").strip():
        await send("Sem a variável `OPENAI_API_KEY` no Railway eu não consigo "
                   "transcrever a fala, então nem ligo o automático.")
        return
    # Só aqui entra o VoiceRecvClient (escuta). No resto, cliente comum.
    vc = await ensure_voice(guild, author, send, recv=True)
    if not vc:
        return
    _auto["enabled"] = True
    _auto["text_channel"] = text_channel
    _auto["last_reply"] = 0.0
    # Espera conectar de verdade antes de escutar (race "Not connected").
    for _ in range(40):
        if vc.is_connected():
            break
        await asyncio.sleep(0.25)
    try:
        vc.listen(voice_recv.BasicSink(_auto_on_audio))
    except Exception:
        await asyncio.sleep(1.5)
        try:
            if not vc.is_connected():
                vc = await ensure_voice(guild, author, send, recv=True)
            vc.listen(voice_recv.BasicSink(_auto_on_audio))
        except Exception as e:
            _auto["enabled"] = False
            print(f"[automatico] listen falhou (retry): {e}", flush=True)
            await send("Não consegui começar a ouvir a call 😅 Tenta `/saircall` e liga de novo.")
            return
    # Passthrough: aceita frame sem DAVE nos primeiros segundos da
    # transição de chave (senão o decrypt falha em rajada no começo).
    try:
        session = vc._connection.dave_session
        if session is not None and hasattr(session, "set_passthrough_mode"):
            session.set_passthrough_mode(True, 10)
            print("[automatico] dave passthrough ligado (10s)", flush=True)
    except Exception as e:
        print(f"[automatico] passthrough falhou (segue sem): {e}", flush=True)
    for k in ("pacotes", "dave_ok", "dave_fail", "opus_skip", "pcm_frames"):
        _auto_stats[k] = 0
    _auto["task"] = asyncio.create_task(_auto_checker())
    print("[automatico] escuta LIGADA", flush=True)
    aviso_chave = (" ⚠️ Mas a `OPENAI_API_KEY` do Railway tá inválida (401): "
                   "eu ouço, só não transcrevo até trocar a chave lá."
                   if _openai_key_invalid else "")
    await send("🎙️ **Modo automático ligado!** Tô ouvindo a call: quando alguém "
               "falar, eu transcrevo e respondo aqui e na voz. "
               "Pra desligar, o ZGY manda `/automatico` de novo." + aviso_chave)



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


def _dave_state(vc):
    """Estado da sessão DAVE (defensivo: atributos internos variam)."""
    if vc is None:
        return "sem cliente de voz"
    conn = getattr(vc, "_connection", None)
    session = getattr(conn, "dave_session", None) if conn else None
    if session is None:
        return "dave_session=None (DAVE nao negociado!)"
    ready = getattr(session, "ready", None)
    can_enc = getattr(conn, "can_encrypt", None)
    proto = getattr(conn, "dave_protocol_version", None)
    return f"dave ready={ready} can_encrypt={can_enc} protocolo={proto}"


async def do_diagnostico(guild, author, send):
    if author.id not in (OWNER_ID, TRUSTED_BOT_ID):
        await send("Diagnóstico só pro ZGY, parceiro. 😎")
        return
    _ensure_opus()
    vc = guild.voice_client if guild else None
    st = guild.me.voice if guild and guild.me else None
    perms = (vc.channel.permissions_for(guild.me)
             if vc is not None and guild and guild.me else None)
    v = _versions()
    linhas = [
        "🩺 **Diagnóstico ZGY VOZ**",
        "versões: " + " · ".join(f"{k} {val}" for k, val in v.items()),
        f"ffmpeg: `{FFMPEG}` encoder_libopus={_ffmpeg_has_libopus()}",
        f"opus carregado={discord.opus.is_loaded()}",
        f"cliente: {_client_name(vc) if vc else 'fora da call'} "
        f"conectado={vc.is_connected() if vc else False} "
        f"tocando={vc.is_playing() if vc else False} "
        f"canal={vc.channel.name if vc else '-'}",
        _dave_state(vc),
        f"estado: self_mute={getattr(st,'self_mute',None)} "
        f"self_deaf={getattr(st,'self_deaf',None)} "
        f"mute={getattr(st,'mute',None)} suppress={getattr(st,'suppress',None)} "
        f"connect={getattr(perms,'connect',None)} speak={getattr(perms,'speak',None)}",
        f"fila: tocando={_music_title(_music['current']) if _music['current'] else '-'} "
        f"esperando={len(_music['queue'])} cache_busca={len(_extract_cache)}",
        f"automatico={'ligado' if _auto['enabled'] else 'desligado'} "
        f"openai_key={'presente' if os.environ.get('OPENAI_API_KEY','').strip() else 'ausente'}"
        f"{' (INVÁLIDA/401)' if _openai_key_invalid else ''}",
        f"escuta: pacotes={_auto_stats['pacotes']} "
        f"dave_ok={_auto_stats['dave_ok']} dave_fail={_auto_stats['dave_fail']} "
        f"opus_pulados={_auto_stats['opus_skip']} pcm_frames={_auto_stats['pcm_frames']}",
        f"última fala: {_auto_stats['ultimo_usuario'] or '-'} "
        f"às {_auto_stats['ultima_fala_em'] or '-'} · "
        f"transcrição: {_auto_stats['ultima_transcricao'] or '-'}",
    ]
    if _auto_stats["ultimo_erro"]:
        linhas.append(f"último erro escuta: {_auto_stats['ultimo_erro']}")
    if _auto["enabled"] and _auto_stats["pacotes"] == 0:
        linhas.append("⚠️ escuta ligada mas ZERO pacotes: ninguém falou ainda, "
                      "ou bot surdo (self_deaf) / fora da call certa.")
    elif _auto["enabled"] and _auto_stats["dave_ok"] == 0 and _auto_stats["dave_fail"] > 0:
        linhas.append("⚠️ pacotes chegam mas DAVE decrypt falha em todos: "
                      "ver log [automatico].")
    if v["davey"].startswith("0.2"):
        linhas.append("⚠️ **davey 0.2.x detectado: é a causa conhecida de "
                      "silêncio total com discord.py 2.7.1.** Redeploy com "
                      "o pin davey<0.2.")
    texto = "\n".join(linhas)
    print("[diagnostico]\n" + texto, flush=True)
    await send(texto)


AJUDA_TEXTO = (
    "**ZGY VOZ — comandos da call** 🎙️ (barra `/` ou `!`, tanto faz)\n"
    "`/call` — entro na tua call (ou no canal ZGY HUB)\n"
    "`/falar <texto>` — falo o texto na call\n"
    "`/tocar <nome ou link>` — toco música: nome ou qualquer link de música "
    "(Spotify, YouTube, SoundCloud, Deezer, Apple Music, Tidal, Amazon Music...). "
    "Se já tiver tocando, entra na fila\n"
    "`/fila` — mostro o que tá tocando e a fila\n"
    "`/pular` — pulo pra próxima da fila\n"
    "`/conversar <texto>` — converso contigo e falo a resposta na call\n"
    "`/automatico` — (só ZGY) ligo/desligo a escuta: ouço a call e respondo sozinho\n"
    "`/parar` — paro o que estiver tocando e limpo a fila\n"
    "`/saircall` — saio da call"
)


def _ok(guild):
    return guild is not None and guild.id == GUILD_ID


# ---------------------------------------------------------------------------
# Comandos com prefixo !
# ---------------------------------------------------------------------------
@bot.event
async def on_ready():
    print(f"ZGY VOZ online como {bot.user} (id {bot.user.id})", flush=True)
    _log_audio_env()


@bot.command(name="call")
async def call_cmd(ctx):
    if _ok(ctx.guild):
        await do_call(ctx.guild, ctx.author, ctx.send)


@bot.command(name="saircall")
async def saircall_cmd(ctx):
    if _ok(ctx.guild):
        await do_saircall(ctx.guild, ctx.send)


@bot.command(name="falar")
async def falar_cmd(ctx, *, texto: str = ""):
    if _ok(ctx.guild):
        await do_falar(ctx.guild, ctx.author, ctx.send, texto)


@bot.command(name="tocar")
async def tocar_cmd(ctx, *, busca: str = ""):
    if _ok(ctx.guild):
        await do_tocar(ctx.guild, ctx.author, ctx.send, busca, ctx.channel)


@bot.command(name="fila")
async def fila_cmd(ctx):
    if _ok(ctx.guild):
        await do_fila(ctx.guild, ctx.send)


@bot.command(name="pular")
async def pular_cmd(ctx):
    if _ok(ctx.guild):
        await do_pular(ctx.guild, ctx.author, ctx.send, ctx.channel)


@bot.command(name="conversar")
async def conversar_cmd(ctx, *, texto: str = ""):
    if _ok(ctx.guild):
        await do_conversar(ctx.guild, ctx.author, ctx.send, texto)


@bot.command(name="automatico")
async def automatico_cmd(ctx):
    if _ok(ctx.guild):
        await do_automatico(ctx.guild, ctx.author, ctx.send, ctx.channel)


@bot.command(name="parar")
async def parar_cmd(ctx):
    if _ok(ctx.guild):
        await do_parar(ctx.guild, ctx.send)


@bot.command(name="diagnostico")
async def diagnostico_cmd(ctx):
    if _ok(ctx.guild):
        await do_diagnostico(ctx.guild, ctx.author, ctx.send)


@bot.command(name="ajuda-voz")
async def ajuda_voz_cmd(ctx):
    if _ok(ctx.guild):
        await ctx.send(AJUDA_TEXTO)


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


@bot.tree.command(name="call", description="Entra na tua call (ou no canal ZGY HUB)", guild=GUILD)
async def call_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_call(interaction.guild, interaction.user, _slash_send(interaction)))


@bot.tree.command(name="saircall", description="Sai da call", guild=GUILD)
async def saircall_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_saircall(interaction.guild, _slash_send(interaction)))


@bot.tree.command(name="falar", description="Fala um texto na call, em português", guild=GUILD)
@app_commands.describe(texto="O que eu devo falar na call")
async def falar_slash(interaction: discord.Interaction, texto: str):
    if not await _safe_defer(interaction):
        return
    await _slash_guard(interaction, do_falar(interaction.guild, interaction.user, _slash_send(interaction), texto))


@bot.tree.command(name="tocar", description="Toca música: nome ou qualquer link de música (entra na fila se já tiver tocando)", guild=GUILD)
@app_commands.describe(busca="Nome da música ou qualquer link de música (Spotify, YouTube, Deezer, Apple Music...)")
async def tocar_slash(interaction: discord.Interaction, busca: str):
    if not await _safe_defer(interaction):
        return
    await _slash_guard(interaction, do_tocar(interaction.guild, interaction.user, _slash_edit_send(interaction), busca, interaction.channel))


@bot.tree.command(name="fila", description="Mostra o que tá tocando e a fila de músicas", guild=GUILD)
async def fila_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_fila(interaction.guild, _slash_send(interaction)))


@bot.tree.command(name="pular", description="Pula pra próxima música da fila", guild=GUILD)
async def pular_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_pular(interaction.guild, interaction.user, _slash_send(interaction), interaction.channel))


@bot.tree.command(name="conversar", description="Conversa com o My Brother (responde no texto e na call)", guild=GUILD)
@app_commands.describe(texto="O que tu quer falar comigo")
async def conversar_slash(interaction: discord.Interaction, texto: str):
    if not await _safe_defer(interaction):
        return
    await _slash_guard(interaction, do_conversar(interaction.guild, interaction.user, _slash_send(interaction), texto))


@bot.tree.command(name="automatico", description="(Só ZGY) Liga/desliga a escuta automática da call", guild=GUILD)
async def automatico_slash(interaction: discord.Interaction):
    if not await _safe_defer(interaction):
        return
    await _slash_guard(interaction, do_automatico(
        interaction.guild, interaction.user, _slash_send(interaction), interaction.channel))


@bot.tree.command(name="parar", description="Para o que estiver tocando/falando", guild=GUILD)
async def parar_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_parar(interaction.guild, _slash_send(interaction)))


@bot.tree.command(name="diagnostico", description="(Só ZGY) Mostra versões e estado da voz/DAVE", guild=GUILD)
async def diagnostico_slash(interaction: discord.Interaction):
    await _slash_guard(interaction, do_diagnostico(
        interaction.guild, interaction.user, _slash_send(interaction)))


@bot.tree.command(name="ajuda-voz", description="Lista os comandos de voz", guild=GUILD)
async def ajuda_voz_slash(interaction: discord.Interaction):
    await interaction.response.send_message(AJUDA_TEXTO)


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
