#!/usr/bin/env python3
"""ZGY VOZ - segundo bot da ZGY HUB, só de voz.

Entra na call, fala texto em português (TTS) e toca música do YouTube.
Bot separado do bot de texto: este NÃO apaga mensagens e NÃO é administrador.

Comandos:
    !call            entra no canal de voz de quem chamou (ou no canal ZGY HUB)
    !saircall        sai da call
    !falar <texto>   fala o texto na call (português)
    !tocar <busca>   toca música do YouTube (link ou nome da música)
    !parar           para o que estiver tocando/falando
    !ajuda-voz       lista os comandos

O token vem da variável de ambiente DISCORD_TOKEN. Nunca cole o token
neste arquivo nem mande pra ninguém: token é senha.
"""

import asyncio
import os
import sys
import tempfile
import time

import discord
from discord.ext import commands

# ---------------------------------------------------------------------------
# Configuração da ZGY HUB
# ---------------------------------------------------------------------------
GUILD_ID = 1557609252749705236          # ZGY HUB - COMMUNITY
VOICE_CHANNEL_ID = 1557966045774352414  # canal de voz ZGY HUB
OWNER_ID = 1493316170437099551          # ZGY (snyc.lua)

MAX_FALAR_CHARS = 200        # tamanho máximo do texto do !falar
COOLDOWN_SECONDS = 10        # espera entre !falar/!tocar da mesma pessoa

intents = discord.Intents.default()
intents.message_content = True   # pra enxergar os comandos (!call etc.)
intents.voice_states = True      # pra saber em qual call a pessoa está

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

_last_use = {}  # user_id -> timestamp do último !falar/!tocar


def on_cooldown(user_id):
    """True se a pessoa usou !falar/!tocar há menos de COOLDOWN_SECONDS."""
    if user_id == OWNER_ID:
        return False  # o dono não tem espera
    now = time.monotonic()
    last = _last_use.get(user_id, 0)
    if now - last < COOLDOWN_SECONDS:
        return True
    _last_use[user_id] = now
    return False


async def ensure_voice(ctx):
    """Garante que o bot está numa call. Retorna o VoiceClient ou None."""
    voice_client = ctx.guild.voice_client if ctx.guild else None
    if voice_client and voice_client.is_connected():
        return voice_client

    # Canal de quem chamou; se a pessoa não estiver em call, canal ZGY HUB.
    channel = None
    if ctx.author.voice and ctx.author.voice.channel:
        channel = ctx.author.voice.channel
    else:
        channel = bot.get_channel(VOICE_CHANNEL_ID)

    if channel is None:
        await ctx.send("Não achei um canal de voz pra entrar. Entra numa call e chama de novo!")
        return None

    try:
        return await channel.connect()
    except discord.ClientException:
        return ctx.guild.voice_client
    except Exception as e:  # permissão faltando, canal cheio etc.
        await ctx.send(f"Não consegui entrar na call ({e}). Confere se tenho permissão de Conectar e Falar.")
        return None


@bot.event
async def on_ready():
    print(f"ZGY VOZ online como {bot.user} (id {bot.user.id})", flush=True)


@bot.command(name="call")
async def call(ctx):
    """Entra na call de quem chamou (ou no canal ZGY HUB)."""
    if ctx.guild is None or ctx.guild.id != GUILD_ID:
        return
    voice_client = await ensure_voice(ctx)
    if voice_client:
        await ctx.send(f"Cheguei! Tô na call **{voice_client.channel.name}**. Manda `!falar oi` pra me ouvir.")


@bot.command(name="saircall")
async def saircall(ctx):
    """Sai da call."""
    if ctx.guild is None or ctx.guild.id != GUILD_ID:
        return
    voice_client = ctx.guild.voice_client
    if voice_client and voice_client.is_connected():
        await voice_client.disconnect()
        await ctx.send("Saí da call. Quando quiser, chama com `!call`.")
    else:
        await ctx.send("Eu nem tô em call agora.")


@bot.command(name="falar")
async def falar(ctx, *, texto: str = ""):
    """Fala o texto na call, em português."""
    if ctx.guild is None or ctx.guild.id != GUILD_ID:
        return
    texto = texto.strip()
    if not texto:
        await ctx.send("Manda o texto junto, tipo: `!falar e aí galera`")
        return
    if len(texto) > MAX_FALAR_CHARS:
        await ctx.send(f"Texto muito grande! No máximo {MAX_FALAR_CHARS} letras.")
        return
    if on_cooldown(ctx.author.id):
        await ctx.send(f"Calma aí! Espera uns {COOLDOWN_SECONDS} segundinhos entre um comando e outro.")
        return

    voice_client = await ensure_voice(ctx)
    if not voice_client:
        return
    if voice_client.is_playing():
        await ctx.send("Tô falando/tocando agora, espera acabar ou manda `!parar`.")
        return

    # Gera o áudio do texto (gTTS = voz do Google Tradutor, português).
    try:
        from gtts import gTTS

        tmp = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        tmp.close()
        await asyncio.to_thread(lambda: gTTS(texto, lang="pt").save(tmp.name))
    except Exception as e:
        await ctx.send(f"Não consegui gerar a voz ({e}).")
        return

    def cleanup(_error):
        try:
            os.unlink(tmp.name)
        except OSError:
            pass

    voice_client.play(discord.FFmpegPCMAudio(tmp.name), after=cleanup)


@bot.command(name="tocar")
async def tocar(ctx, *, busca: str = ""):
    """Toca música do YouTube: !tocar <link ou nome da música>."""
    if ctx.guild is None or ctx.guild.id != GUILD_ID:
        return
    busca = busca.strip()
    if not busca:
        await ctx.send("Manda o nome ou o link, tipo: `!tocar funk animado`")
        return
    if on_cooldown(ctx.author.id):
        await ctx.send(f"Calma aí! Espera uns {COOLDOWN_SECONDS} segundinhos entre um comando e outro.")
        return

    voice_client = await ensure_voice(ctx)
    if not voice_client:
        return
    if voice_client.is_playing():
        await ctx.send("Já tá tocando algo. Manda `!parar` primeiro.")
        return

    await ctx.send("Procurando a música, peraí...")
    try:
        import yt_dlp

        ydl_opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "default_search": "ytsearch1",
        }
        query = busca if busca.startswith("http") else f"ytsearch1:{busca}"
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = await asyncio.to_thread(lambda: ydl.extract_info(query, download=False))
        if "entries" in info:
            info = info["entries"][0]
        stream_url = info["url"]
        title = info.get("title", "música")
    except Exception as e:
        await ctx.send(f"Não consegui achar/tocar essa música ({e}).")
        return

    ffmpeg_opts = {
        "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
        "options": "-vn",
    }
    voice_client.play(discord.FFmpegPCMAudio(stream_url, **ffmpeg_opts))
    await ctx.send(f"Tocando agora: **{title}** 🎵")


@bot.command(name="parar")
async def parar(ctx):
    """Para o que estiver tocando/falando."""
    if ctx.guild is None or ctx.guild.id != GUILD_ID:
        return
    voice_client = ctx.guild.voice_client
    if voice_client and voice_client.is_playing():
        voice_client.stop()
        await ctx.send("Parei!")
    else:
        await ctx.send("Não tá tocando nada agora.")


@bot.command(name="ajuda-voz")
async def ajuda_voz(ctx):
    """Lista os comandos de voz."""
    if ctx.guild is None or ctx.guild.id != GUILD_ID:
        return
    await ctx.send(
        "**ZGY VOZ — comandos da call** 🎙️\n"
        "`!call` — entro na tua call (ou no canal ZGY HUB)\n"
        "`!falar <texto>` — falo o texto na call\n"
        "`!tocar <nome ou link>` — toco música do YouTube\n"
        "`!parar` — paro o que estiver tocando\n"
        "`!saircall` — saio da call"
    )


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
