#!/usr/bin/env python3
"""ZGY VOZ - segundo bot da ZGY HUB, só de voz.

Entra na call, fala texto em português (TTS), toca música e conversa
como o My Brother (malandro leve, sem xingar a galera).

Comandos (barra / e prefixo ! funcionam igual):
    /call  !call              entra na call de quem chamou (ou canal ZGY HUB)
    /saircall  !saircall      sai da call
    /falar  !falar <texto>    fala o texto na call (português)
    /tocar  !tocar <busca>    toca música: nome, link do YouTube ou link do Spotify
    /conversar  !conversar <texto>  conversa com o My Brother (texto + voz na call)
    /automatico !automatico   liga/desliga a escuta automática (só o ZGY):
                              ouve quem fala na call e responde sozinho
    /parar  !parar            para o que estiver tocando/falando
    /ajuda-voz  !ajuda-voz    lista os comandos

Spotify: o Spotify não libera o áudio pra bot tocar direto (DRM). Então,
quando mandam link do Spotify, o bot descobre o nome/artista pelo oEmbed
público do Spotify e toca a faixa correspondente.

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
import importlib.metadata
import io
import platform
import threading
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
                   options=None, cleanup=None, on_fail=None):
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
        auto_on = bool(globals().get("_auto", {}).get("enabled"))
        if _is_recv_client(voice_client) == bool(recv) or (auto_on and not recv):
            print(f"[call] já na call cliente={_client_name(voice_client)} "
                  f"automatico={'ligado' if auto_on else 'desligado'}", flush=True)
            await _unmute(guild, voice_client)
            return voice_client
        # Cliente errado: troca reconectando no mesmo canal.
        channel = voice_client.channel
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
    """Fala o texto na call. TTS da OpenAI (voz anime) com fallback gTTS."""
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


def extract_track(busca, excluir=None):
    """Acha uma faixa tocável. Retorna (stream_url, titulo, fonte) ou None.

    Cadeia: YouTube com vários player_client (sem cookies) e, se barrar,
    busca no SoundCloud (scsearch5, pulando faixa DRM/quebrada). Erros vão
    só pro log do servidor, nunca pro chat.
    """
    t0 = time.monotonic()
    deadline = t0 + SEARCH_TIMEOUT
    print(f"[tocar] buscando {busca!r}", flush=True)
    is_url = busca.startswith("http://") or busca.startswith("https://")
    yt_match = YOUTUBE_URL_RE.search(busca)
    is_youtube = bool(yt_match) or "youtube.com" in busca or "youtu.be" in busca

    # 1) YouTube (busca por nome, link do YouTube ou nome vindo do Spotify)
    if excluir != "YouTube" and (is_youtube or not is_url):
        query = busca if is_url else f"ytsearch1:{busca}"
        for client in YOUTUBE_PLAYER_CLIENTS:
            if time.monotonic() > deadline:
                print("[tocar] estourou o teto de tempo antes do YouTube", flush=True)
                return None
            try:
                info = _ydl_extract(query, player_client=client)
            except Exception as e:
                print(f"[tocar] YouTube client={client} falhou: {e}", flush=True)
                continue
            if info:
                print(f"[tocar] YouTube client={client} OK em {time.monotonic()-t0:.1f}s: {info.get('title')}", flush=True)
                return info["url"], info.get("title", "música"), "YouTube"
            print(f"[tocar] YouTube client={client} sem resultado em {time.monotonic()-t0:.1f}s pra: {busca!r}", flush=True)
    elif is_url and excluir != "link":
        # Link de outro site: tenta direto uma vez.
        try:
            info = _ydl_extract(busca)
            if info:
                return info["url"], info.get("title", "música"), "link"
        except Exception as e:
            print(f"[tocar] link direto falhou: {e}", flush=True)

    # 2) SoundCloud: busca pelo nome (se era link do YouTube, descobre o nome)
    nome = None if is_url else busca
    if nome is None and yt_match:
        try:
            nome = _youtube_title(yt_match.group(1))
        except Exception as e:
            print(f"[tocar] oEmbed do YouTube falhou: {e}", flush=True)
    if excluir != "SoundCloud" and nome and time.monotonic() < deadline:
        try:
            info = _ydl_extract(f"scsearch3:{nome}")
        except Exception as e:
            print(f"[tocar] SoundCloud falhou: {e}", flush=True)
            info = None
        if info:
            print(f"[tocar] SoundCloud OK em {time.monotonic()-t0:.1f}s: {info.get('title')}", flush=True)
            return info["url"], info.get("title", "música"), "SoundCloud"
    print(f"[tocar] nada tocável em {time.monotonic()-t0:.1f}s pra: {busca!r}", flush=True)
    return None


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
    if voice_client.is_playing():
        await send("Tô falando/tocando agora, espera acabar ou manda `/parar`.")
        return
    if not await speak(voice_client, texto):
        await send("Não consegui gerar a voz agora, tenta de novo.")


async def do_tocar(guild, author, send, busca):
    busca = (busca or "").strip()
    if not busca:
        await send("Manda o nome ou o link, tipo: `/tocar funk animado` ou cola um link do Spotify.")
        return
    if on_cooldown(author.id):
        await send(f"Calma aí! Espera uns {COOLDOWN_SECONDS} segundinhos entre um comando e outro.")
        return
    await send("🔎 Procurando...")
    voice_client = await ensure_voice(guild, author, send)
    if not voice_client:
        return
    if voice_client.is_playing():
        await send("Já tá tocando algo. Manda `/parar` primeiro.")
        return

    # Link do Spotify? Descobre o nome e toca a faixa correspondente.
    try:
        spotify = await asyncio.wait_for(resolve_spotify(busca), timeout=15)
    except Exception:
        spotify = None
    spotify_titulo = None
    if spotify:
        tipo, spotify_titulo = spotify
        if not spotify_titulo:
            await send("Não consegui ler esse link do Spotify. Tenta o nome da música direto.")
            return
        busca = spotify_titulo
        if tipo in ("playlist", "album"):
            await send(f"🎧 Do Spotify: **{spotify_titulo}** ({tipo}). "
                       "Vou tocar a faixa correspondente que eu achar; playlist inteira eu não enfileiro ainda.")
        else:
            await send(f"🎧 Do Spotify: **{spotify_titulo}**. 🔎 Procurando pra tocar...")

    try:
        resultado = await asyncio.wait_for(
            asyncio.to_thread(extract_track, busca), timeout=SEARCH_TIMEOUT + 5
        )
    except asyncio.TimeoutError:
        print(f"[tocar] busca estourou {SEARCH_TIMEOUT + 5}s pra {busca!r}", flush=True)
        resultado = None
    except Exception as e:
        print(f"[tocar] erro inesperado buscando {busca!r}: {e}", flush=True)
        resultado = None
    if not resultado:
        # Nada de erro cru no chat: só o recado amigável (detalhe no log).
        await send("Eita, não consegui tocar essa agora 😅 "
                   "Tenta outro nome, um link do Spotify ou outra música.")
        return
    # Toca; se o ffmpeg morrer em <3s com erro (ex.: 403 do googlevideo,
    # que extrai mas barra o stream), tenta AUTOMATICAMENTE a outra fonte
    # (YouTube <-> SoundCloud) em vez de deixar a call muda.
    async def _tocar_resultado(resultado, ja_eh_fallback=False):
        stream_url, title, fonte = resultado
        vc = guild.voice_client
        if vc is None or not vc.is_connected():
            vc = await ensure_voice(guild, author, send)
            if not vc:
                return
        if vc.is_playing():
            _stop_playing(vc)
            await asyncio.sleep(0.5)

        def _on_fail(dur, error):
            # Roda na thread do player: agenda no loop do bot.
            if ja_eh_fallback or fonte not in ("YouTube", "SoundCloud"):
                asyncio.run_coroutine_threadsafe(
                    send("Achei a música, mas a fonte barrou a reprodução 😅 "
                         "Tenta outro nome ou link do Spotify."), bot.loop)
                return
            asyncio.run_coroutine_threadsafe(_fallback(fonte), bot.loop)

        try:
            _play_with_log(
                vc, "tocar", stream_url,
                before_options=(
                    "-nostdin -reconnect 1 -reconnect_streamed 1 "
                    "-reconnect_delay_max 5 "
                    '-user_agent "Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                    'AppleWebKit/537.36 (KHTML, like Gecko) '
                    'Chrome/131.0.0.0 Safari/537.36"'),
                options="-vn", on_fail=_on_fail)
            print(f"[tocar] play() ok via {fonte}: {title}", flush=True)
        except Exception as e:
            print(f"[tocar] falha ao tocar: {type(e).__name__}: {e}", flush=True)
            _log_audio_env()
            await send("Achei a música, mas não consegui tocar ela na call 😅 Tenta de novo.")
            return
        if spotify_titulo:
            await send(f"Tocando agora: **{spotify_titulo}** 🎵 (via {fonte}: {title})")
        else:
            await send(f"Tocando agora: **{title}** 🎵 (via {fonte})")

    async def _fallback(fonte_que_falhou):
        outra = "SoundCloud" if fonte_que_falhou == "YouTube" else "YouTube"
        print(f"[tocar] playback via {fonte_que_falhou} morreu rápido; "
              f"tentando {outra}", flush=True)
        await send(f"⚠️ A fonte {fonte_que_falhou} barrou o áudio. "
                   f"Tentando pelo {outra}...")
        try:
            alt = await asyncio.wait_for(
                asyncio.to_thread(extract_track, busca, fonte_que_falhou),
                timeout=SEARCH_TIMEOUT + 5)
        except Exception as e:
            print(f"[tocar] fallback {outra} falhou: {e}", flush=True)
            alt = None
        if not alt:
            await send("Eita, a outra fonte também não achou 😅 "
                       "Tenta outro nome ou um link do Spotify.")
            return
        await _tocar_resultado(alt, ja_eh_fallback=True)

    await _tocar_resultado(resultado)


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
    if voice_client and voice_client.is_playing():
        _stop_playing(voice_client)
        await send("Parei!")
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
    "`/tocar <nome ou link>` — toco música (nome, YouTube ou link do Spotify)\n"
    "`/conversar <texto>` — converso contigo e falo a resposta na call\n"
    "`/automatico` — (só ZGY) ligo/desligo a escuta: ouço a call e respondo sozinho\n"
    "`/parar` — paro o que estiver tocando\n"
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
        await do_tocar(ctx.guild, ctx.author, ctx.send, busca)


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


@bot.tree.command(name="tocar", description="Toca música: nome, link do YouTube ou link do Spotify", guild=GUILD)
@app_commands.describe(busca="Nome da música, link do YouTube ou link do Spotify")
async def tocar_slash(interaction: discord.Interaction, busca: str):
    if not await _safe_defer(interaction):
        return
    await _slash_guard(interaction, do_tocar(interaction.guild, interaction.user, _slash_edit_send(interaction), busca))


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
