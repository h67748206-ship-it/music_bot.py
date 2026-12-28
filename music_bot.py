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


download_lock = asyncio.Semaphore(1)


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
    async with download_lock:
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
        self.msg, self.png, self.color = None, None, None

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
                                                 before_options="-loglevel warning -threads 1", options="-vn")
                    loop = asyncio.get_running_loop()
                    t["duration"] = info.get("duration") or t.get("duration") or 0
                    self.png, self.color = await make_image(t, info.get("thumbnail"))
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
                await self.status(t["title"])
                await refresh_panels()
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

    async def status(self, title=None):
        activity = discord.Activity(type=discord.ActivityType.listening, name=title[:100] if title else "m!play")
        try:
            await BOTS[self.idx].change_presence(activity=activity)
        except Exception as e:
            print("Statut:", e)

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
        await self.status()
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
    mask = Image.new("L", (280, 280), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, 279, 279), 28, fill=255)
    shadow = Image.new("L", img.size, 0)
    ImageDraw.Draw(shadow).rounded_rectangle((45, 50, 325, 330), 28, fill=160)
    img.paste((0, 0, 0), (0, 0), shadow.filter(ImageFilter.GaussianBlur(14)))
    img.paste(ImageOps.fit(art, (280, 280)), (35, 35), mask)
    d = ImageDraw.Draw(img)
    def line(y, text, size, color):
        font = ImageFont.load_default(size)
        if d.textlength(text, font=font) > 520:
            while text and d.textlength(text + "...", font=font) > 520:
                text = text[:-1]
            text += "..."
        d.text((345, y), text, font=font, fill=color)
    color = art.resize((1, 1)).getpixel((0, 0))
    peak = max(color) or 1
    color = tuple(min(255, c * 230 // peak) for c in color)
    line(95, "EN LECTURE", 24, color)
    line(140, title, 46, "white")
    line(210, artist, 28, (180, 185, 195))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue(), discord.Colour.from_rgb(*color)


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
    box = ui.Container(accent_colour=p.color)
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


banner_cache = {}


def draw_banner(avatars):
    w, h = 1200, 420
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    for y in range(h):
        d.line((0, y, w, y), fill=(10 + y // 14, 18 + y // 9, 55 + y // 4))
    rnd = random.Random(25)
    for _ in range(220):
        x, y, r = rnd.randrange(w), rnd.randrange(h), rnd.choice((1, 2, 2, 3))
        d.ellipse((x - r, y - r, x + r, y + r), fill=(235, 240, 255))
    d.ellipse((1070, 60, 1140, 130), fill=(255, 240, 190))
    d.ellipse((-200, 355, 700, 560), fill=(232, 240, 252))
    d.ellipse((500, 365, 1450, 570), fill=(245, 248, 255))
    for x, size in ((55, 1.3), (360, 1.0), (840, 1.0), (1150, 1.3)):
        d.rectangle((x - 8, 375, x + 8, 400), fill=(100, 60, 35))
        for k in range(3):
            top, half = 380 - int((k * 42 + 75) * size), int((62 - k * 13) * size)
            d.polygon([(x, top), (x - half, top + int(70 * size)), (x + half, top + int(70 * size))],
                      fill=(30, 120 + k * 15, 70))
        d.ellipse((x - 9, 380 - int(159 * size) - 9, x + 9, 380 - int(159 * size) + 9), fill=(255, 210, 60))
    for x in range(0, w, 40):
        y = 14 + int(22 * abs(((x % 240) - 120) / 120))
        d.line((x, y, x + 40, 14 + int(22 * abs((((x + 40) % 240) - 120) / 120))), fill=(40, 90, 50), width=3)
        color = rnd.choice(((235, 60, 70), (255, 200, 60), (70, 200, 120), (80, 160, 255)))
        d.ellipse((x - 7, y, x + 7, y + 20), fill=color)
    step = w // (len(avatars) + 1)
    for n, raw in enumerate(avatars, 1):
        cx, cy, r = n * step, 235, 105
        try:
            face = ImageOps.fit(Image.open(io.BytesIO(raw)).convert("RGB"), (r * 2, r * 2))
        except Exception:
            face = Image.new("RGB", (r * 2, r * 2), (88, 101, 242))
        mask = Image.new("L", face.size, 0)
        ImageDraw.Draw(mask).ellipse((0, 0, r * 2 - 1, r * 2 - 1), fill=255)
        d.ellipse((cx - r - 10, cy - r - 10, cx + r + 10, cy + r + 10), fill=(80, 230, 140))
        img.paste(face, (cx - r, cy - r), mask)
        # bonnet de Noël
        d.polygon([(cx - 78, cy - 78), (cx + 20, cy - 172), (cx + 112, cy - 62), (cx + 68, cy - 76)],
                  fill=(205, 35, 50))
        d.line((cx - 82, cy - 72, cx + 68, cy - 82), fill=(255, 255, 255), width=28)
        d.ellipse((cx + 92, cy - 82, cx + 132, cy - 42), fill=(255, 255, 255))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


async def panel_files():
    if BANNER:
        return []
    key = tuple(b.user.display_avatar.url for b in BOTS if b.user)
    if key not in banner_cache:
        raws = [await b.user.display_avatar.replace(size=256, format="png").read() for b in BOTS if b.user]
        banner_cache[key] = await asyncio.to_thread(draw_banner, raws)
    return [discord.File(io.BytesIO(banner_cache[key]), "noel.png")]


class SearchModal(ui.Modal, title="Chercher une musique"):
    query = ui.TextInput(label="Titre ou artiste", max_length=100)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        tracks = await search(self.query.value)
        if not tracks:
            return await i.followup.send("❌ Rien trouvé.", ephemeral=True)
        await i.followup.send(view=search_view(tracks, i.user, i.channel_id), ephemeral=True)


class Panel(ui.LayoutView):
    def __init__(self, guild_id=0):
        super().__init__(timeout=None)
        box = ui.Container(accent_colour=discord.Colour.from_rgb(205, 35, 50))
        box.add_item(ui.MediaGallery(discord.MediaGalleryItem(BANNER or "attachment://noel.png")))
        box.add_item(ui.TextDisplay(f"## 🎄 {E_MUSIC} Musique en vocal 🎅\n-# Joyeux Noël ❄️"))
        box.add_item(ui.Separator())
        options, free = [], 0
        for idx, bot in enumerate(BOTS):
            name = bot.user.name if bot.user else f"Bot {idx+1}"
            busy = (idx, guild_id) in players
            free += not busy
            if busy:
                vc = players[(idx, guild_id)].vc
                state = f"🔴 occupé dans <#{vc.channel.id}>" if vc and vc.channel else "🔴 occupé"
                song = players[(idx, guild_id)].current
                if song and vc and vc.channel:
                    ids = [u for u in vc.channel.voice_states if u not in {b.user.id for b in BOTS if b.user}]
                    who = " ".join(f"<@{u}>" for u in ids[:8])
                    state += f"\n{E_MUSIC} **{song['title'][:70]}**\n-# 🎧 {who or 'personne'}"
            else:
                state = f"{E_CHECK} libre"
            text = ui.TextDisplay(f"### {name}\n{state}")
            if bot.user:
                box.add_item(ui.Section(text, accessory=ui.Thumbnail(bot.user.display_avatar.url)))
            else:
                box.add_item(text)
            options.append(discord.SelectOption(label=f"Appeler {name}", value=str(idx), emoji=E_CALL))
        options.append(discord.SelectOption(label="Voir le guide", value="guide", emoji="🎁"))
        box.add_item(ui.Separator())
        box.add_item(ui.TextDisplay(f"{E_CALL} **Bots libres** {free} sur {len(BOTS)}\n"
                                    f"{E_KEY} `m!play` `m!skip` `m!pause` `m!queue` `m!stop` `m!help`\n"
                                    "-# Le bot rejoint ton salon et repart tout seul quand il se vide"))
        self.select = ui.Select(placeholder="🎄 Appeler un bot, ou voir le guide",
                                options=options, custom_id="panel")
        self.select.callback = self.pick
        box.add_item(ui.ActionRow(self.select))
        buttons = []
        for label, emoji, cid, action in (("Chercher une musique", "🔍", "panel:search", self.ask),
                                          ("Ma playlist", E_PLAY, "panel:playlist", self.my_playlist),
                                          ("Mes stats", "📊", "panel:stats", self.my_stats)):
            b = ui.Button(label=label, emoji=emoji, custom_id=cid)
            b.callback = action
            buttons.append(b)
        box.add_item(ui.ActionRow(*buttons))
        guild = main.get_guild(guild_id)
        if guild:
            bots = {b.user.id for b in BOTS if b.user}
            count = sum(u not in bots for ch in guild.voice_channels for u in ch.voice_states)
            box.add_item(ui.TextDisplay(f"-# {E_VOLUME} {count} en vocal sur le serveur"))
        self.add_item(box)

    async def ask(self, i):
        await i.response.send_modal(SearchModal())

    async def my_playlist(self, i):
        lists = my_lists(i.user.id)
        if not lists:
            return await i.response.send_message("Ajoute une playlist : `m!spotify <lien>`", ephemeral=True)
        if len(lists) > 1:
            return await i.response.send_message(view=playlist_menu(i.user, i.channel_id), ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            msg = await start_playlist(i.user, i.channel_id, lists[0][0])
        except commands.CommandError as e:
            msg = f"❌ {e}"
        await i.followup.send(msg, ephemeral=True)

    async def my_stats(self, i):
        uid = i.user.id
        secs = db.execute("SELECT COALESCE(SUM(secs),0) FROM plays WHERE user=?", (uid,)).fetchone()[0]
        likes = db.execute("SELECT COUNT(*) FROM likes WHERE user=?", (uid,)).fetchone()[0]
        await i.response.send_message(view=card(
            f"## 📊 Tes stats\n{E_CALL} Vocal : {fmt(total_voc(i.guild_id, uid))}\n"
            f"{E_MUSIC} Écoute : {fmt(secs)}\n{E_HEART} Titres aimés : {likes}"), ephemeral=True)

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
        await i.message.edit(view=Panel(i.guild_id), attachments=await panel_files())


async def refresh_panels():
    for cid, mid in db.execute("SELECT * FROM panels").fetchall():
        ch = main.get_channel(cid)
        if ch:
            try:
                await ch.get_partial_message(mid).edit(view=Panel(ch.guild.id), attachments=await panel_files())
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


@main.command(aliases=["panel"])
@commands.has_permissions(manage_guild=True)
async def setup(ctx, channel: discord.TextChannel = None):
    """Pose le panneau (remplace l'ancien). m!setup [#salon]"""
    channel = channel or ctx.channel
    old = db.execute("SELECT message FROM panels WHERE channel=?", (channel.id,)).fetchone()
    if old:
        try:
            await channel.get_partial_message(old[0]).delete()
        except discord.HTTPException:
            pass
    m = await channel.send(view=Panel(ctx.guild.id), files=await panel_files())
    db.execute("REPLACE INTO panels VALUES(?,?)", (channel.id, m.id))
    db.commit()
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


@main.command()
async def help(ctx):
    await ctx.send(view=card(
        f"## {E_KEY} Toutes les commandes",
        f"### {E_MUSIC} Écouter\n"
        f"{E_PLAY} `m!play <titre ou lien>` lancer une musique\n"
        f"{E_PAUSE} `m!pause` `m!resume` pause, reprendre\n"
        f"{E_NEXT} `m!skip` suivante\n"
        f"{E_PREVIOUS} `m!previous` précédente\n"
        f"{E_VOLUME} `m!volume <1-500>` volume\n"
        f"{E_STOP} `m!stop` tout arrêter",
        f"### {E_QUEUE} La file\n"
        "`m!queue` voir la file\n`m!shuffle` mélanger\n"
        f"{E_LOOP} `m!loop <off|track|queue>` répéter\n"
        "`m!remove <numéro>` `m!clear` retirer, vider\n`m!nowplaying` musique en cours",
        f"### {E_HEART} Toi\n"
        "`m!spotify <lien> [nom]` ajouter une playlist\n`m!start [nom] [shuffle]` choisir et lancer\n`m!unlink <nom>` retirer\n"
        "`m!playlist [@membre]` titres aimés\n"
        f"{E_LYRICS} `m!lyrics` paroles\n`m!wrapped` tes stats d'écoute",
        f"### {E_CHECK} Vocal\n"
        "`m!voc` qui est en vocal\n`m!top` top du temps vocal\n`m!stats [@membre]` temps d'un membre\n"
        "`m!roulette` `m!rouletteoff` roulette vocale (admin)",
        f"### {E_SETTINGS} Réglages\n"
        "`m!setup [#salon]` poser le panneau (admin)\n`m!test` tester le son\n`m!nomoove @membre` `m!nomoovelist` anti move/mute (propriétaire)\\n`m!help` cette liste"))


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
db.execute("CREATE TABLE IF NOT EXISTS playlists(user INT, id TEXT, name TEXT, PRIMARY KEY(user,id))")


async def spotify_tracks(pid):
    """Lit une playlist publique via le lecteur intégré de Spotify (non officiel)."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15),
                                     headers={"User-Agent": "Mozilla/5.0"}) as s:
        async with s.get(f"https://open.spotify.com/embed/playlist/{pid}") as r:
            page = await r.text()
    data = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    entity = json.loads(data.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    name = entity.get("name") or entity.get("title") or "Ma playlist"
    return name, [{"title": t["title"], "artist": t.get("subtitle") or "Inconnu",
             "duration": (t.get("duration") or 0) // 1000,
             "url": f"scsearch1:{t['title']} {t.get('subtitle', '')}"} for t in entity["trackList"]]


@main.command()
async def spotify(ctx, link: str, *, name: str = ""):
    m = re.search(r"open\.spotify\.com/(?:intl-[\w-]+/)?playlist/([A-Za-z0-9]+)", link)
    if not m:
        return await reply(ctx, "❌ Colle un lien du type `https://open.spotify.com/playlist/…`")
    async with ctx.typing():
        try:
            found, tracks = await spotify_tracks(m.group(1))
        except Exception as e:
            print("Spotify:", repr(e), flush=True)
            return await reply(ctx, "❌ Playlist illisible (vérifie qu'elle est publique).")
    name = (name or found)[:80]
    db.execute("REPLACE INTO playlists VALUES(?,?,?)", (ctx.author.id, m.group(1), name))
    db.commit()
    await reply(ctx, f"{E_CHECK} **{name}** ajoutée ({len(tracks)} titres). Tape `m!start`")


def my_lists(uid):
    return db.execute("SELECT id, name FROM playlists WHERE user=? LIMIT 25", (uid,)).fetchall()


def playlist_menu(user, channel_id, shuffle=False):
    select = ui.Select(placeholder="Choisis ta playlist", options=[
        discord.SelectOption(label=name[:100], value=pid, emoji=E_MUSIC) for pid, name in my_lists(user.id)])

    async def pick(i):
        if i.user.id != user.id:
            return await i.response.send_message("Ce n'est pas ton menu.", ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            msg = await start_playlist(i.user, channel_id, select.values[0], shuffle)
        except commands.CommandError as e:
            msg = f"❌ {e}"
        await i.followup.send(msg, ephemeral=True)
    select.callback = pick
    return card(f"## {E_QUEUE} Tes playlists", rows=[[select]])


async def start_playlist(member, channel_id, pid, shuffle=False):
    try:
        name, tracks = await spotify_tracks(pid)
    except Exception as e:
        print("Spotify:", repr(e), flush=True)
        return "❌ Playlist illisible (vérifie qu'elle est publique)."
    if not tracks:
        return "❌ Playlist vide."
    p = await get_player(member, channel_id)
    p.text_id = channel_id
    if shuffle:
        random.shuffle(tracks)
    p.queue[:] = tracks  # remplace la file par la playlist choisie
    await p.next()
    await p.update_card()
    return f"{E_MUSIC} **{name}** : {len(tracks)} titres dans la file"


@main.command()
async def start(ctx, *, choice: str = ""):
    shuffle = "shuffle" in choice.lower().split()
    wanted = " ".join(w for w in choice.split() if w.lower() != "shuffle").lower()
    lists = my_lists(ctx.author.id)
    if not lists:
        return await reply(ctx, "Ajoute d'abord une playlist : `m!spotify <lien>`")
    matches = [pid for pid, name in lists if wanted and wanted in name.lower()]
    if not matches and len(lists) > 1:
        return await ctx.send(view=playlist_menu(ctx.author, ctx.channel.id, shuffle))
    async with ctx.typing():
        msg = await start_playlist(ctx.author, ctx.channel.id, matches[0] if matches else lists[0][0], shuffle)
    await reply(ctx, msg)


@main.command()
async def unlink(ctx, *, name: str):
    gone = db.execute("DELETE FROM playlists WHERE user=? AND lower(name)=lower(?)", (ctx.author.id, name)).rowcount
    db.commit()
    await reply(ctx, "🗑️ Playlist retirée" if gone else "❌ Aucune playlist à ce nom.")


panel_task = None


@main.listen("on_voice_state_update")
async def panel_count(member, before, after):
    """Met le panneau à jour au plus une fois toutes les 30 s."""
    global panel_task
    if before.channel == after.channel or (panel_task and not panel_task.done()):
        return
    async def later():
        await asyncio.sleep(30)
        await refresh_panels()
    panel_task = asyncio.create_task(later())


# ---------- Anti move / mute ----------
OWNER_ID = int(os.getenv("OWNER_ID") or 1535245254209577060)
db.execute("CREATE TABLE IF NOT EXISTS nomove(guild INT, user INT, PRIMARY KEY(guild,user))")
move_counts = {}  # entrée du journal d'audit -> nombre de déplacements déjà vus


def protected(gid, uid):
    return uid == OWNER_ID or db.execute("SELECT 1 FROM nomove WHERE guild=? AND user=?", (gid, uid)).fetchone()


async def moved_by(guild, channel):
    """Qui vient de déplacer quelqu'un vers ce salon ? None si personne."""
    found = None
    async for e in guild.audit_logs(limit=10, action=discord.AuditLogAction.member_move):
        count = getattr(e.extra, "count", 1)
        old = move_counts.get(e.id)
        move_counts[e.id] = count
        fresh = (discord.utils.utcnow() - e.created_at).total_seconds() < 15
        if getattr(e.extra.channel, "id", None) == channel.id and (count > old if old else fresh):
            found = found or e.user_id
    return found


@main.listen("on_ready")
async def prime_audit():
    for g in main.guilds:
        try:
            async for e in g.audit_logs(limit=20, action=discord.AuditLogAction.member_move):
                move_counts[e.id] = getattr(e.extra, "count", 1)
        except discord.HTTPException:
            print("Anti-move : permission « Voir les logs du serveur » manquante")


@main.listen("on_voice_state_update")
async def guard(member, before, after):
    if not after.channel or not protected(member.guild.id, member.id):
        return
    try:
        fix = {}
        if after.mute:
            fix["mute"] = False
        if after.deaf:
            fix["deafen"] = False
        if fix:
            await member.edit(**fix, reason="Protection nomoove")
        if before.channel and before.channel != after.channel:
            await asyncio.sleep(1)  # laisse le journal d'audit se mettre à jour
            author = await moved_by(member.guild, after.channel)
            bots = {b.user.id for b in BOTS if b.user}
            if author and author not in bots and author not in (OWNER_ID, member.id):
                await member.move_to(before.channel, reason="Protection nomoove")
    except discord.HTTPException as e:
        print("Anti-move:", e)


def owner_only():
    async def check(ctx):
        if ctx.author.id != OWNER_ID:
            raise commands.CheckFailure("Commande réservée au propriétaire.")
        return True
    return commands.check(check)


@main.command(aliases=["nomove"])
@owner_only()
async def nomoove(ctx, member: discord.Member):
    """Ajoute ou retire un membre de la liste protégée."""
    key = (ctx.guild.id, member.id)
    if db.execute("DELETE FROM nomove WHERE guild=? AND user=?", key).rowcount:
        msg = f"🔓 <@{member.id}> n'est plus protégé"
    else:
        db.execute("INSERT INTO nomove VALUES(?,?)", key)
        msg = f"{E_CHECK} <@{member.id}> est protégé (move et mute)"
    db.commit()
    await reply(ctx, msg)


@main.command()
@owner_only()
async def nomoovelist(ctx):
    rows = db.execute("SELECT user FROM nomove WHERE guild=?", (ctx.guild.id,)).fetchall()
    await reply(ctx, f"## {E_SETTINGS} Protégés\n<@{OWNER_ID}> (toi)\n" + "\n".join(f"<@{r[0]}>" for r in rows))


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
