import io, json, os, re, sys, time, random, asyncio, sqlite3, tempfile
import aiohttp, discord, imageio_ffmpeg, yt_dlp
from aiohttp import web
from discord import ui
from discord.ext import commands
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

# TOKENS = token1,token2,token3 (le 1er lit les commandes, les 3 jouent)
ENV = {k.strip().upper(): v for k, v in os.environ.items()}
RAW = ENV.get("TOKENS") or ENV.get("TOKEN") or ENV.get("DISCORD_TOKEN") or ""
TOKENS = [t.strip().strip("\"'") for t in RAW.split(",") if t.strip().strip("\"'")]
PREFIX = "m!"
BANNER = os.getenv("BANNER_URL")  # lien direct vers ta bannière (optionnel)
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
YDL = {"format": "bestaudio/best", "quiet": True, "noplaylist": False,
       "default_search": "ytsearch", "extract_flat": "in_playlist"}
if os.path.exists("cookies.txt"):
    YDL["cookiefile"] = "cookies.txt"

db = sqlite3.connect("music.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS likes(user INT, title TEXT, url TEXT, UNIQUE(user,url));
CREATE TABLE IF NOT EXISTS plays(user INT, title TEXT, artist TEXT, secs INT);
CREATE TABLE IF NOT EXISTS panels(channel INT PRIMARY KEY, message INT);
""")

intents = discord.Intents.default()
intents.message_content = True
main = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None,
                    allowed_mentions=discord.AllowedMentions.none())
BOTS = [main] + [discord.Client(intents=discord.Intents.default()) for _ in TOKENS[1:]]
players = {}  # (index du bot, guild_id) -> Player

E_KEY = "<:messagekey:1585689106694930583>"
E_MUSIC = "<:music:1585689126785785938>"
E_CHECK = "<:rosettediscountcheck:1585689089464729734>"
E_CALL = "<:phonecall:1585688011503304824>"
E_HEART = "<:heart:1585691452900380816>"
E_STOP = "<:stop:1585691632181841940>"
E_VOLUME = "<:volume:1585691655384866956>"
E_LOOP = "<:loop:1585691475654479963>"
E_LYRICS = "<:lyrics:1585691492301676796>"
E_NEXT = "<:next:1585691512329470012>"
E_PAUSE = "<:pause:1585691532923768934>"
E_PLAY = "<:play:1585691552456384543>"
E_PREVIOUS = "<:previous:1585691572748427464>"
E_QUEUE = "<:queue:1585691600590209216>"
E_SETTINGS = "<:settings:1585691617031888986>"


def card(*blocks, rows=()):
    view = ui.LayoutView(timeout=None)
    box = ui.Container()
    for i, b in enumerate(blocks):
        if i:
            box.add_item(ui.Separator())
        box.add_item(ui.TextDisplay(b[:3500]))
    for r in rows:
        box.add_item(ui.ActionRow(*r))
    view.add_item(box)
    return view


async def extract(query, flat=True):
    opts = YDL if flat else {**YDL, "extract_flat": False, "noplaylist": True}
    def run():
        with yt_dlp.YoutubeDL(opts) as y:
            return y.extract_info(query, download=False)
    return await asyncio.to_thread(run)


async def download(url, name):
    """Télécharge la musique : FFmpeg lit ensuite un fichier local."""
    opts = {**YDL, "extract_flat": False, "noplaylist": True, "overwrites": True,
            "outtmpl": os.path.join(tempfile.gettempdir(), name + ".%(ext)s"),
            "max_filesize": 60 * 1024 * 1024, "ffmpeg_location": FFMPEG}
    def run():
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=True)
            if "entries" in info:
                info = info["entries"][0]
            path = info["requested_downloads"][0]["filepath"]
            if not os.path.exists(path):
                raise RuntimeError("fichier absent (trop gros ?)")
            return info, path
    return await asyncio.to_thread(run)


class Player:
    def __init__(self, idx, guild, channel_id):
        self.idx, self.guild, self.text_id = idx, guild, channel_id
        self.queue, self.history = [], []
        self.current = None
        self.volume, self.loop = 1.0, "off"
        self.skipping = False
        self.lock = asyncio.Lock()
        self.started = 0
        self.paused_at = None
        self.msg, self.png = None, None

    @property
    def vc(self):
        return self.guild.voice_client

    async def say(self, view):
        ch = BOTS[self.idx].get_channel(self.text_id)
        if ch:
            try:
                await ch.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    def record(self):
        if not (self.current and self.started and self.vc and self.vc.channel):
            return
        secs = int(time.time() - self.started)
        for m in self.vc.channel.members:
            if not m.bot:
                db.execute("INSERT INTO plays VALUES(?,?,?,?)",
                           (m.id, self.current["title"], self.current["artist"], secs))
        db.commit()
        self.started = 0

    async def next(self):
        async with self.lock:
            vc = self.vc
            if not vc or vc.is_playing() or vc.is_paused():
                return
            while self.queue:
                t = self.queue.pop(0)
                try:
                    info, path = await download(t["url"], f"music_{self.idx}_{self.guild.id}")
                    t["title"] = info.get("title") or t["title"]
                    t["artist"] = info.get("artist") or info.get("uploader") or "Inconnu"
                    size = os.path.getsize(path)
                    print(f"Fichier prêt : {t['title']} ({size // 1024} Ko)", flush=True)
                    src = discord.FFmpegPCMAudio(path, executable=FFMPEG, stderr=sys.stderr,
                                                 before_options="-loglevel warning", options="-vn")
                    loop = asyncio.get_running_loop()
                    t["duration"] = info.get("duration") or t.get("duration") or 0
                    self.png = await make_image(t, info.get("thumbnail"))
                    self.current, self.started, self.paused_at = t, time.time(), None
                    vc.play(discord.PCMVolumeTransformer(src, self.volume),
                            after=lambda e: (print(f"Fin de lecture, erreur : {e}", flush=True),
                                             asyncio.run_coroutine_threadsafe(self.ended(), loop)))
                except Exception as e:
                    print("Lecture:", e)
                    self.current = None
                    if re.search(r"youtube\.com|youtu\.be", t["url"]):
                        found = await search(clean(t["title"]), "sc")
                        if found:
                            self.queue.insert(0, found[0])
                            await self.say(card(f"🔁 YouTube bloque, je passe sur SoundCloud : **{found[0]['title']}**"))
                            continue
                    await self.say(card(f"❌ Impossible de lire **{t['title']}**"))
                    continue
                await self.send_card()
                return
            self.current = None

    async def ended(self):
        self.record()
        await self.delete_card()
        if self.current:
            if self.loop == "track" and not self.skipping:
                self.queue.insert(0, self.current)
            else:
                self.history.append(self.current)
                if self.loop == "queue":
                    self.queue.append(dict(self.current))
        self.skipping = False
        await self.next()

    def file(self):
        return discord.File(io.BytesIO(self.png), "np.png")

    async def send_card(self):
        ch = BOTS[self.idx].get_channel(self.text_id)
        if ch:
            try:
                self.msg = await ch.send(view=player_view(self), file=self.file())
            except discord.HTTPException as e:
                print("Lecteur:", e)

    async def update_card(self):
        if self.msg and self.current:
            try:
                await self.msg.edit(view=player_view(self), attachments=[self.file()])
            except discord.HTTPException:
                pass

    async def delete_card(self):
        msg, self.msg = self.msg, None
        if msg:
            try:
                await msg.delete()
            except discord.HTTPException:
                pass

    async def set_pause(self, pause):
        if pause and self.vc.is_playing():
            self.vc.pause()
            self.paused_at = time.time()
        elif not pause and self.vc.is_paused():
            self.started += time.time() - (self.paused_at or time.time())
            self.paused_at = None
            self.vc.resume()
        await self.update_card()

    async def previous(self):
        if not self.history:
            return False
        prev = self.history.pop()
        if self.current:
            self.queue[:0] = [prev, self.current]
            self.current = None
            self.vc.stop()
        else:
            self.queue.insert(0, prev)
            await self.next()
        return True

    async def cycle_loop(self):
        modes = ["off", "track", "queue"]
        self.loop = modes[(modes.index(self.loop) + 1) % 3]
        await self.update_card()

    def skip(self):
        self.skipping = True
        self.vc.stop()

    async def destroy(self):
        self.record()
        await self.delete_card()
        self.queue.clear()
        self.current, self.loop = None, "off"
        players.pop((self.idx, self.guild.id), None)
        if self.vc:
            await self.vc.disconnect(force=True)
        await refresh_panels()


def like(user_id, t):
    db.execute("INSERT OR IGNORE INTO likes VALUES(?,?,?)", (user_id, t["title"], t["url"]))
    db.commit()


def duration(sec):
    sec = int(sec or 0)
    return f"{sec // 60:02}:{sec % 60:02}" if sec else "direct"


def draw_image(title, artist, raw):
    try:
        art = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        art = Image.new("RGB", (400, 400), (40, 40, 60))
    img = ImageOps.fit(art, (900, 350)).filter(ImageFilter.GaussianBlur(28))
    img = Image.blend(img, Image.new("RGB", img.size, (10, 15, 25)), 0.5)
    img.paste(ImageOps.fit(art, (280, 280)), (35, 35))
    d = ImageDraw.Draw(img)
    def line(y, text, size, color):
        font = ImageFont.load_default(size)
        if d.textlength(text, font=font) > 520:
            while text and d.textlength(text + "...", font=font) > 520:
                text = text[:-1]
            text += "..."
        d.text((345, y), text, font=font, fill=color)
    line(95, "EN LECTURE", 24, (60, 220, 150))
    line(140, title, 46, "white")
    line(210, artist, 28, (180, 185, 195))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


async def make_image(t, url):
    raw = b""
    if url:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
                async with s.get(url) as r:
                    raw = await r.read()
        except Exception as e:
            print("Miniature:", e)
    return await asyncio.to_thread(draw_image, t["title"], t["artist"], raw)


def player_view(p):
    t, paused = p.current, p.paused_at is not None
    view = ui.LayoutView(timeout=None)
    box = ui.Container()
    box.add_item(ui.MediaGallery(discord.MediaGalleryItem("attachment://np.png")))
    if paused:
        status = f"{E_PAUSE} En pause"
    else:
        end = f", fin <t:{int(p.started + t['duration'])}:R>" if t["duration"] else ""
        status = f"{E_PLAY} Lancé <t:{int(p.started)}:R>{end}"
    mode = {"off": "aucune", "track": "musique", "queue": "file"}[p.loop]
    box.add_item(ui.TextDisplay(f"{status}, `{duration(t['duration'])}`\n"
                                f"-# {E_VOLUME} {int(p.volume * 100)} %, {E_LOOP} {mode}, {E_QUEUE} {len(p.queue)} en attente"))
    def button(action, emoji, label=None, style=discord.ButtonStyle.secondary):
        return ui.Button(emoji=emoji, label=label, style=style, custom_id=f"ctl:{p.idx}:{action}")
    box.add_item(ui.ActionRow(button("previous", E_PREVIOUS), button("pause", E_PLAY if paused else E_PAUSE),
                              button("skip", E_NEXT), button("loop", E_LOOP),
                              button("stop", E_STOP, style=discord.ButtonStyle.danger)))
    box.add_item(ui.ActionRow(button("like", E_HEART), button("session", E_SETTINGS, "Gère ta session"),
                              button("lyrics", E_LYRICS, "Paroles")))
    view.add_item(box)
    return view


def session_view(p):
    def button(label, action):
        b = ui.Button(label=label)
        async def click(i):
            if not i.user.voice or not p.vc or i.user.voice.channel != p.vc.channel:
                return await i.response.send_message("Rejoins le salon du bot.", ephemeral=True)
            await i.response.defer()
            action()
            if p.vc.source:
                p.vc.source.volume = p.volume
            await i.edit_original_response(view=session_view(p))
            await p.update_card()
        b.callback = click
        return b
    lines = "\n".join(f"`{n}.` {t['title'][:70]}" for n, t in enumerate(p.queue[:10], 1)) or "File vide"
    return card(f"## {E_SETTINGS} Ta session\n{E_VOLUME} {int(p.volume * 100)} %", lines, rows=[[
        button("Volume -10", lambda: setattr(p, "volume", max(0.01, p.volume - 0.1))),
        button("Volume +10", lambda: setattr(p, "volume", min(5.0, p.volume + 0.1))),
        button("Mélanger", lambda: random.shuffle(p.queue)),
        button("Vider", p.queue.clear)]])


async def find_lyrics(t):
    title = re.sub(r"[\(\[].*?[\)\]]", "", t["title"]).strip()
    async with aiohttp.ClientSession() as s:
        async with s.get("https://lrclib.net/api/search", params={"q": title}) as r:
            data = await r.json() if r.status == 200 else []
    text = next((d["plainLyrics"] for d in data if d.get("plainLyrics")), None)
    return card(f"## {title[:100]}\n{text}" if text else "Paroles introuvables.")


async def on_control(i: discord.Interaction):
    cid = (i.data or {}).get("custom_id", "")
    if not cid.startswith("ctl:"):
        return
    _, idx, action = cid.split(":")
    p = players.get((int(idx), i.guild_id))
    if not p or not p.vc or not p.current or not i.user.voice or i.user.voice.channel != p.vc.channel:
        return await i.response.send_message("Rejoins le salon du bot pendant une musique.", ephemeral=True)
    if action == "session":
        return await i.response.send_message(view=session_view(p), ephemeral=True)
    await i.response.defer(ephemeral=True, thinking=True)
    msg = "✅"
    if action == "lyrics":
        return await i.followup.send(view=await find_lyrics(p.current), ephemeral=True)
    if action == "pause":
        await p.set_pause(p.paused_at is None)
    elif action == "skip":
        p.skip()
    elif action == "previous":
        if not await p.previous():
            msg = "Aucune musique précédente."
    elif action == "loop":
        await p.cycle_loop()
    elif action == "like":
        like(i.user.id, p.current)
        msg = "❤️ Ajouté à ta playlist"
    elif action == "stop":
        await p.destroy()
    await i.followup.send(msg, ephemeral=True)


def clean(title):
    return re.sub(r"[\(\[].*?[\)\]]", "", title).strip() or title


async def youtube_title(url):
    if not re.search(r"youtube\.com|youtu\.be", url):
        return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
            async with s.get("https://www.youtube.com/oembed", params={"url": url, "format": "json"}) as r:
                return (await r.json()).get("title") if r.status == 200 else None
    except Exception as e:
        print("Titre:", e)
        return None


def to_track(e):
    return {"title": e.get("title") or "Sans titre", "artist": e.get("uploader") or e.get("channel") or "Inconnu",
            "url": e.get("webpage_url") or e.get("url"), "duration": e.get("duration") or 0}


async def search(query, source=None):
    engines = {"yt": ("ytsearch", "YouTube"), "sc": ("scsearch", "SoundCloud")}
    keys = [source] if source else (["yt", "sc"] if "cookiefile" in YDL else ["sc"])
    n = 10 if len(keys) == 1 else 5
    results = await asyncio.gather(*(extract(f"{engines[k][0]}{n}:{query}") for k in keys),
                                   return_exceptions=True)
    tracks = []
    for k, info in zip(keys, results):
        if isinstance(info, Exception):
            print("Recherche:", info)
            continue
        tracks += [{**to_track(e), "source": engines[k][1]} for e in info.get("entries", []) if e]
    return tracks[:10]


def added(tracks):
    name = tracks[0]["title"] if len(tracks) == 1 else f"{len(tracks)} musiques"
    return card("## ✅ Ajouté à la file", f"> **{name}**")


def search_view(tracks, author, channel_id):
    lines = "\n".join(
        f"**{n}.** 🎵 [{discord.utils.escape_markdown(t['title'][:55])}](<{t['url']}>)\n"
        f"-# 🎤 {t['artist'][:30]}, {t['source']}, ⏱️ {duration(t['duration'])}"
        for n, t in enumerate(tracks, 1))
    select = ui.Select(placeholder="Choisis une musique", options=[
        discord.SelectOption(label=t["title"][:100], description=t["artist"][:100], value=str(n))
        for n, t in enumerate(tracks)])

    async def pick(i):
        if i.user.id != author.id:
            return await i.response.send_message("Fais ta propre recherche avec m!play.", ephemeral=True)
        await i.response.defer()
        try:
            p = await get_player(i.user, channel_id)
        except commands.CommandError as e:
            return await i.followup.send(f"❌ {e}", ephemeral=True)
        track = dict(tracks[int(select.values[0])])
        p.queue.append(track)
        await p.say(added([track]))
        await p.next()
        await p.update_card()
    select.callback = pick
    return card(lines, "-# Source : SoundCloud\n-# Bandcamp, Mixcloud : colle le lien", rows=[[select]])


async def get_player(member, channel_id, join=True, wanted=None):
    """Retourne le player du salon du membre, ou appelle un bot libre."""
    if not member.voice or not member.voice.channel:
        raise commands.CommandError("Rejoins un salon vocal d'abord.")
    vchan = member.voice.channel
    for (idx, gid), p in players.items():
        if gid == member.guild.id and p.vc and p.vc.channel.id == vchan.id:
            return p
    if not join:
        raise commands.CommandError("Aucun bot dans ton salon.")
    for idx, bot in enumerate(BOTS):
        if wanted is not None and idx != wanted:
            continue
        guild = bot.get_guild(member.guild.id)
        if not guild or (idx, guild.id) in players:
            continue
        p = players[(idx, guild.id)] = Player(idx, guild, channel_id)
        try:
            if guild.voice_client:
                await guild.voice_client.disconnect(force=True)
            await guild.get_channel(vchan.id).connect(self_deaf=True)
        except Exception:
            players.pop((idx, guild.id), None)
            raise commands.CommandError("Connexion impossible (vérifie les permissions).")
        await refresh_panels()
        return p
    raise commands.CommandError("Aucun bot libre.")


# ---------- Panneau et guide ----------
PAGES = [
    ("Musique", "Rejoins un salon vocal puis tape `m!play <titre>`"),
    ("Écouter", "`m!play <titre ou lien>`\nLancer ou ajouter une musique\n`m!pause` `m!resume`\nMettre en pause, reprendre\n"
                "`m!skip` `m!previous`\nMusique suivante, précédente\n`m!volume <1-500>`\nRégler le volume\n"
                "`m!stop`\nTout arrêter et faire partir le bot\n\n> SoundCloud : `m!play sc <titre>`"),
    ("La file", "`m!queue`\nVoir les musiques à venir\n`m!shuffle`\nMélanger la file\n`m!loop <off|track|queue>`\n"
                "Répéter la musique ou la file\n`m!remove <numéro>` `m!clear`\nRetirer une musique, vider la file\n\n"
                "> `m!nowplaying` montre la musique en cours"),
    ("Toi", "`m!playlist [@membre]`\nLes titres aimés\n`m!lyrics`\nLes paroles de la musique en cours\n"
            "`m!wrapped`\nTes titres, artistes et temps d'écoute\n\n> Le ❤️ du lecteur ajoute la musique à ta playlist"),
]


def guide(n):
    select = ui.Select(options=[discord.SelectOption(label=t, value=str(i), default=i == n)
                                for i, (t, _) in enumerate(PAGES)])
    prev = ui.Button(label="Précédent")
    num = ui.Button(label=f"{n+1}/{len(PAGES)}", disabled=True)
    nxt = ui.Button(label="Suivant")

    async def go(i, page):
        await i.response.edit_message(view=guide(page % len(PAGES)))
    select.callback = lambda i: go(i, int(select.values[0]))
    prev.callback = lambda i: go(i, n - 1)
    nxt.callback = lambda i: go(i, n + 1)
    return card(f"## {PAGES[n][0]}", PAGES[n][1], rows=[[select], [prev, num, nxt]])


class Panel(ui.LayoutView):
    def __init__(self, guild_id=0):
        super().__init__(timeout=None)
        box = ui.Container()
        if BANNER:
            box.add_item(ui.MediaGallery(discord.MediaGalleryItem(BANNER)))
        lines, options, free = [], [], 0
        for idx, bot in enumerate(BOTS):
            name = bot.user.name if bot.user else f"Bot {idx+1}"
            busy = (idx, guild_id) in players
            free += not busy
            lines.append(f"{'🔴' if busy else E_CHECK} **{name}** {'occupé' if busy else 'libre'}")
            options.append(discord.SelectOption(label=f"Appeler {name}", value=str(idx), emoji=E_CALL))
        options.append(discord.SelectOption(label="Voir le guide", value="guide", emoji="📖"))
        box.add_item(ui.TextDisplay(f"## {E_MUSIC} Musique en vocal"))
        box.add_item(ui.Separator())
        box.add_item(ui.TextDisplay(f"> {E_CALL} **Bots libres** {free} sur {len(BOTS)}\n> " + "\n> ".join(lines)))
        box.add_item(ui.Separator())
        box.add_item(ui.TextDisplay(f"> {E_KEY} **Commandes** `m!play` `m!skip` `m!pause` `m!resume` `m!queue` `m!stop`\n"
                                    "-# Le bot rejoint ton salon et repart tout seul quand il se vide"))
        self.select = ui.Select(placeholder="Appeler un bot, ou voir le guide",
                                options=options, custom_id="panel")
        self.select.callback = self.pick
        box.add_item(ui.ActionRow(self.select))
        self.add_item(box)

    async def pick(self, i):
        v = self.select.values[0]
        if v == "guide":
            return await i.response.send_message(view=guide(0), ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            p = await get_player(i.user, i.channel_id, wanted=int(v))
            msg = f"✅ **{BOTS[p.idx].user.name}** est dans ton salon."
        except commands.CommandError as e:
            msg = f"❌ {e}"
        await i.followup.send(msg, ephemeral=True)
        await i.message.edit(view=Panel(i.guild_id))


async def refresh_panels():
    for cid, mid in db.execute("SELECT * FROM panels").fetchall():
        ch = main.get_channel(cid)
        if ch:
            try:
                await ch.get_partial_message(mid).edit(view=Panel(ch.guild.id))
            except discord.NotFound:
                db.execute("DELETE FROM panels WHERE channel=?", (cid,))
                db.commit()
            except discord.HTTPException:
                pass


# ---------- Commandes ----------
async def reply(ctx, text):
    await ctx.send(view=card(text))


def active(ctx):
    return get_player(ctx.author, ctx.channel.id, join=False)


@main.command()
@commands.has_permissions(manage_guild=True)
async def panel(ctx):
    m = await ctx.send(view=Panel(ctx.guild.id))
    db.execute("REPLACE INTO panels VALUES(?,?)", (ctx.channel.id, m.id))
    db.commit()


@main.command()
async def help(ctx):
    await ctx.send(view=guide(0))


@main.command(aliases=["p"])
async def play(ctx, *, query):
    if not query.startswith(("http://", "https://")):
        source = None
        if query[:3] in ("yt ", "sc "):
            source, query = query[:2], query[3:]
        if not ctx.author.voice:
            return await reply(ctx, "❌ Rejoins un salon vocal d'abord.")
        async with ctx.typing():
            tracks = await search(query, source)
        if not tracks:
            return await reply(ctx, "❌ Rien trouvé.")
        return await ctx.send(view=search_view(tracks, ctx.author, ctx.channel.id))
    if not re.match(r"https?://([\w-]+\.)*(youtube\.com|youtu\.be|soundcloud\.com|bandcamp\.com|mixcloud\.com)/", query):
        return await reply(ctx, "❌ Lien non accepté.")
    p = await get_player(ctx.author, ctx.channel.id)
    p.text_id = ctx.channel.id
    async with ctx.typing():
        try:
            info = await extract(query)
        except Exception as e:
            print(e)
            title = await youtube_title(query)
            found = await search(clean(title), "sc") if title else []
            if not found:
                return await reply(ctx, "❌ Lien illisible.")
            info = {"title": found[0]["title"], "uploader": found[0]["artist"],
                    "url": found[0]["url"], "duration": found[0]["duration"]}
    entries = info.get("entries") if "entries" in info else [info]
    tracks = [to_track(e) for e in list(entries)[:100] if e]
    if not tracks:
        return await reply(ctx, "❌ Rien trouvé.")
    p.queue += tracks
    await p.say(added(tracks))
    await p.next()
    await p.update_card()


@main.command()
async def pause(ctx):
    await (await active(ctx)).set_pause(True)
    await reply(ctx, "⏸️ Pause")


@main.command()
async def resume(ctx):
    await (await active(ctx)).set_pause(False)
    await reply(ctx, "▶️ Reprise")


@main.command()
async def skip(ctx):
    (await active(ctx)).skip()
    await reply(ctx, "⏭️ Suivante")


@main.command()
async def previous(ctx):
    ok = await (await active(ctx)).previous()
    await reply(ctx, "⏮️ Précédente" if ok else "Aucune musique précédente.")


@main.command()
async def volume(ctx, v: commands.Range[int, 1, 500]):
    p = await active(ctx)
    p.volume = v / 100
    if p.vc.source:
        p.vc.source.volume = p.volume
    await reply(ctx, f"🔊 Volume : {v}%")


@main.command()
async def stop(ctx):
    await (await active(ctx)).destroy()
    await reply(ctx, "⏹️ Arrêté")


@main.command()
async def queue(ctx):
    p = await active(ctx)
    text = "\n".join(f"`{i}.` {t['title'][:80]}" for i, t in enumerate(p.queue[:20], 1))
    await reply(ctx, f"## La file ({len(p.queue)})\n{text or 'Vide'}")


@main.command()
async def shuffle(ctx):
    random.shuffle((await active(ctx)).queue)
    await reply(ctx, "🔀 File mélangée")


@main.command()
async def loop(ctx, mode="track"):
    if mode not in ("off", "track", "queue"):
        return await reply(ctx, "`m!loop <off|track|queue>`")
    (await active(ctx)).loop = mode
    await reply(ctx, f"🔁 Répétition : {mode}")


@main.command()
async def remove(ctx, n: int):
    p = await active(ctx)
    if not 1 <= n <= len(p.queue):
        return await reply(ctx, "Numéro invalide.")
    await reply(ctx, f"🗑️ {p.queue.pop(n-1)['title']}")


@main.command()
async def clear(ctx):
    (await active(ctx)).queue.clear()
    await reply(ctx, "🧹 File vidée")


@main.command(aliases=["np"])
async def nowplaying(ctx):
    p = await active(ctx)
    await reply(ctx, f"🎵 **{p.current['title']}**" if p.current else "Rien en cours.")


@main.command()
async def playlist(ctx, member: discord.Member = None):
    member = member or ctx.author
    rows = db.execute("SELECT title FROM likes WHERE user=? ORDER BY rowid DESC LIMIT 20", (member.id,)).fetchall()
    await reply(ctx, f"## ❤️ {member.display_name}\n" + ("\n".join(f"• {r[0][:80]}" for r in rows) or "Aucun titre aimé."))


@main.command()
async def lyrics(ctx):
    p = await active(ctx)
    if not p.current:
        return await reply(ctx, "Rien en cours.")
    await ctx.send(view=await find_lyrics(p.current))


@main.command()
async def wrapped(ctx):
    u = ctx.author.id
    total = db.execute("SELECT COALESCE(SUM(secs),0) FROM plays WHERE user=?", (u,)).fetchone()[0]
    def top(col):
        rows = db.execute(f"SELECT {col}, COUNT(*) c FROM plays WHERE user=? GROUP BY {col} ORDER BY c DESC LIMIT 5", (u,))
        return "\n".join(f"`{i}.` {n[:70]} ({c})" for i, (n, c) in enumerate(rows, 1)) or "Rien"
    await ctx.send(view=card(f"## 🎁 Ton wrapped\n⏱️ {total // 60} min d'écoute",
                             f"**Titres**\n{top('title')}", f"**Artistes**\n{top('artist')}"))


@main.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument, commands.RangeError)):
        return await reply(ctx, "❌ Mauvaise utilisation, voir `m!help`")
    if isinstance(error, commands.CommandInvokeError):
        print(repr(error.original))
        return await reply(ctx, "❌ Erreur.")
    await reply(ctx, f"❌ {error}")


@main.command()
async def test(ctx):
    """Joue un bip de 5 s et affiche l'état du vocal."""
    from importlib.metadata import version, PackageNotFoundError
    p = await get_player(ctx.author, ctx.channel.id)
    vc = p.vc
    if vc.is_playing() or vc.is_paused():
        return await reply(ctx, "Fais m!stop puis relance m!test.")
    def v(name):
        try:
            return version(name)
        except PackageNotFoundError:
            return "ABSENT"
    vc.play(discord.FFmpegPCMAudio("sine=frequency=440:duration=5", executable=FFMPEG,
                                   before_options="-f lavfi", options="-vn", stderr=sys.stderr))
    await asyncio.sleep(3)
    conn = getattr(vc, "_connection", None)
    dave = getattr(conn, "dave_session", None)
    me = vc.guild.me.voice
    report = "\n".join([
        f"discord.py {v('discord.py')}, davey {v('davey')}, PyNaCl {v('PyNaCl')}",
        f"connecté: {vc.is_connected()}, lecture: {vc.is_playing()}",
        f"opus chargé: {discord.opus.is_loaded()}",
        f"DAVE version: {getattr(conn, 'dave_protocol_version', '?')}, prêt: {getattr(dave, 'ready', '?')}",
        f"mute serveur: {me.mute if me else '?'}, suppress: {me.suppress if me else '?'}",
        f"paquets envoyés: {getattr(vc, 'sequence', '?')}, latence: {vc.latency:.2f}s",
    ])
    print(report, flush=True)
    await reply(ctx, f"## 🔧 Test\n{report}")


# ---------- Stats vocales ----------
db.execute("CREATE TABLE IF NOT EXISTS voc(guild INT, user INT, secs INT, PRIMARY KEY(guild,user))")
joined = {}  # (guild, user) -> heure d'arrivée


def fmt(sec):
    h, m = divmod(int(sec) // 60, 60)
    return f"{h} h {m:02}" if h else f"{m} min"


def total_voc(gid, uid):
    row = db.execute("SELECT secs FROM voc WHERE guild=? AND user=?", (gid, uid)).fetchone()
    start = joined.get((gid, uid))
    return (row[0] if row else 0) + (int(time.time() - start) if start else 0)


@main.listen("on_voice_state_update")
async def track_voc(member, before, after):
    if member.bot:
        return
    key = (member.guild.id, member.id)
    if after.channel and after.channel != member.guild.afk_channel:
        joined.setdefault(key, time.time())
    elif key in joined:
        secs = int(time.time() - joined.pop(key))
        db.execute("INSERT INTO voc VALUES(?,?,?) ON CONFLICT(guild,user) DO UPDATE SET secs=secs+excluded.secs",
                   (*key, secs))
        db.commit()


@main.listen("on_ready")
async def already_in_voice():
    for g in main.guilds:
        for ch in g.voice_channels:
            for uid in ch.voice_states:
                m = g.get_member(uid)
                if ch != g.afk_channel and not (m and m.bot):
                    joined.setdefault((g.id, uid), time.time())


@main.command()
async def voc(ctx):
    bot_ids = {b.user.id for b in BOTS if b.user}
    blocks, total, muted, stream, cam = [], 0, 0, 0, 0
    for ch in [*ctx.guild.voice_channels, *ctx.guild.stage_channels]:
        states = {u: v for u, v in ch.voice_states.items()
                  if u not in bot_ids and not getattr(ctx.guild.get_member(u), "bot", False)}
        if not states:
            continue
        total += len(states)
        muted += sum(v.self_mute or v.mute for v in states.values())
        stream += sum(v.self_stream for v in states.values())
        cam += sum(v.self_video for v in states.values())
        names = ", ".join(f"<@{u}>" for u in list(states)[:20])
        blocks.append(f"**{ch.name}** ({len(states)})\n{names}")
    head = f"## {E_VOLUME} {total} en vocal\n🔇 {muted} muets, 🖥️ {stream} en stream, 📷 {cam} en caméra"
    await ctx.send(view=card(head, "\n".join(blocks)[:3000] or "Personne en vocal."))


@main.command()
async def top(ctx):
    gid = ctx.guild.id
    users = {r[0] for r in db.execute("SELECT user FROM voc WHERE guild=?", (gid,))}
    users |= {u for g, u in joined if g == gid}
    rank = sorted(users, key=lambda u: total_voc(gid, u), reverse=True)[:10]
    lines = "\n".join(f"`{n}.` <@{u}> : {fmt(total_voc(gid, u))}" for n, u in enumerate(rank, 1))
    await reply(ctx, f"## {E_CHECK} Top vocal\n{lines or 'Aucune donnée.'}")


@main.command()
async def stats(ctx, member: discord.Member = None):
    member = member or ctx.author
    await reply(ctx, f"## {E_CALL} {member.display_name}\nTemps en vocal : {fmt(total_voc(ctx.guild.id, member.id))}")


# ---------- Roulette vocale ----------
db.execute("CREATE TABLE IF NOT EXISTS roulette(guild INT PRIMARY KEY, channel INT)")


@main.command()
@commands.has_permissions(manage_guild=True)
async def roulette(ctx, channel: discord.VoiceChannel = None):
    """Choisit (ou crée) le salon roulette. m!roulette off pour le désactiver."""
    if not channel:
        channel = await ctx.guild.create_voice_channel("🎲 Roulette")
    db.execute("REPLACE INTO roulette VALUES(?,?)", (ctx.guild.id, channel.id))
    db.commit()
    await reply(ctx, f"## 🎲 Roulette activée\nRejoins {channel.mention} pour être envoyé au hasard.")


@main.command()
@commands.has_permissions(manage_guild=True)
async def rouletteoff(ctx):
    db.execute("DELETE FROM roulette WHERE guild=?", (ctx.guild.id,))
    db.commit()
    await reply(ctx, "🎲 Roulette désactivée")


@main.listen("on_voice_state_update")
async def spin(member, before, after):
    if member.bot or not after.channel or before.channel == after.channel:
        return
    guild = member.guild
    row = db.execute("SELECT channel FROM roulette WHERE guild=?", (guild.id,)).fetchone()
    if not row or after.channel.id != row[0]:
        return
    choices = []
    for ch in guild.voice_channels:
        perms = ch.permissions_for(member)
        full = ch.user_limit and len(ch.voice_states) >= ch.user_limit
        if ch.id != row[0] and ch != guild.afk_channel and ch != before.channel \
                and perms.view_channel and perms.connect and not full:
            choices.append(ch)
    if choices:
        try:
            await member.move_to(random.choice(choices), reason="Roulette vocale")
        except discord.HTTPException as e:
            print("Roulette:", e)


# ---------- Playlist Spotify ----------
db.execute("CREATE TABLE IF NOT EXISTS spotify(user INT PRIMARY KEY, playlist TEXT)")


async def spotify_tracks(pid):
    """Lit une playlist publique via le lecteur intégré de Spotify (non officiel)."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15),
                                     headers={"User-Agent": "Mozilla/5.0"}) as s:
        async with s.get(f"https://open.spotify.com/embed/playlist/{pid}") as r:
            page = await r.text()
    data = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    entity = json.loads(data.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    return [{"title": t["title"], "artist": t.get("subtitle") or "Inconnu",
             "duration": (t.get("duration") or 0) // 1000,
             "url": f"scsearch1:{t['title']} {t.get('subtitle', '')}"} for t in entity["trackList"]]


@main.command()
async def spotify(ctx, link: str):
    m = re.search(r"open\.spotify\.com/(?:intl-[\w-]+/)?playlist/([A-Za-z0-9]+)", link)
    if not m:
        return await reply(ctx, "❌ Colle un lien du type `https://open.spotify.com/playlist/…`")
    db.execute("REPLACE INTO spotify VALUES(?,?)", (ctx.author.id, m.group(1)))
    db.commit()
    await reply(ctx, f"{E_CHECK} Playlist liée. Rejoins un vocal et tape `m!start`")


@main.command()
async def start(ctx, mode: str = ""):
    row = db.execute("SELECT playlist FROM spotify WHERE user=?", (ctx.author.id,)).fetchone()
    if not row:
        return await reply(ctx, "Lie d'abord ta playlist : `m!spotify <lien>`")
    p = await get_player(ctx.author, ctx.channel.id)
    p.text_id = ctx.channel.id
    async with ctx.typing():
        try:
            tracks = await spotify_tracks(row[0])
        except Exception as e:
            print("Spotify:", repr(e), flush=True)
            return await reply(ctx, "❌ Playlist illisible (vérifie qu'elle est publique).")
    if not tracks:
        return await reply(ctx, "❌ Playlist vide.")
    if mode == "shuffle":
        random.shuffle(tracks)
    p.queue += tracks
    await reply(ctx, f"{E_MUSIC} {len(tracks)} musiques de ta playlist ajoutées")
    await p.next()
    await p.update_card()


# ---------- Événements et lancement ----------
def auto_leave(idx, bot):
    async def on_voice_state_update(member, before, after):
        p = players.get((idx, member.guild.id))
        if not p or not p.vc:
            return
        if member.id == bot.user.id and after.channel is None:
            await asyncio.sleep(5)
            if p.vc and p.vc.is_connected():
                return
            return await p.destroy()
        if p.vc.channel and all(m.bot for m in p.vc.channel.members):
            await asyncio.sleep(30)
            if p.vc and p.vc.channel and all(m.bot for m in p.vc.channel.members):
                await p.destroy()
    return on_voice_state_update


async def setup_hook():
    main.add_view(Panel())
main.setup_hook = setup_hook
main.add_listener(on_control, "on_interaction")
main.add_listener(auto_leave(0, main), "on_voice_state_update")


def wire(idx, client):  # les boutons envoyés par les bots 2 et 3
    client.event(auto_leave(idx, client))
    async def on_interaction(i):
        await on_control(i)
    client.event(on_interaction)


for n, c in enumerate(BOTS[1:], 1):
    wire(n, c)


async def run():
    discord.utils.setup_logging()
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 8080))).start()
    await asyncio.gather(*(b.start(t) for b, t in zip(BOTS, TOKENS)))


if __name__ == "__main__":
    if not TOKENS:
        found = [k for k in os.environ if "TOK" in k.upper()]
        raise SystemExit(f"Aucun token lu. Variables contenant TOK : {found or 'aucune'} (vide si listée ici)")
    asyncio.run(run())
