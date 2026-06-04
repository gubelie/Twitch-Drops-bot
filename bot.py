import discord
from discord.ext import commands, tasks
import aiohttp
import json
import os
import asyncio
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
TWITCH_CLIENT_ID = os.getenv("TWITCH_CLIENT_ID")
TWITCH_CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET")
CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "0"))
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "720"))

CACHE_FILE = "known_drops.json"

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

twitch_token = None
known_drop_ids: set = set()


# ── Twitch OAuth ──────────────────────────────────────────────────────────────

async def get_twitch_token(session: aiohttp.ClientSession) -> str:
    """Holt einen App-Access-Token von Twitch."""
    url = "https://id.twitch.tv/oauth2/token"
    params = {
        "client_id": TWITCH_CLIENT_ID,
        "client_secret": TWITCH_CLIENT_SECRET,
        "grant_type": "client_credentials",
    }
    async with session.post(url, params=params) as r:
        r.raise_for_status()
        data = await r.json()
        return data["access_token"]


# ── Twitch Drops API ──────────────────────────────────────────────────────────

async def fetch_drop_campaigns(session: aiohttp.ClientSession, token: str) -> list[dict]:
    """
    Ruft alle aktiven Drop-Kampagnen ab.
    Twitch-Endpunkt: GET /helix/drops/entitlements  → gibt nur eigene Entitlements.
    Für Kampagnen-Details nutzen wir den undokumentierten GQL-Endpunkt,
    der auch TwitchDropsMiner verwendet.
    """
    url = "https://gql.twitch.tv/gql"
    headers = {
        "Client-Id": "kimne78kx3ncx6brgo4mv6wki5h1ko",  # offizieller Web-Client-ID
        "Content-Type": "application/json",
    }
    payload = [
        {
            "operationName": "ViewerDropsDashboard",
            "extensions": {
                "persistedQuery": {
                    "version": 1,
                    "sha256Hash": "e8b98b52bbd7ccd37d0b671ad0d47be5238caa5bea0d3267"
                                  "66c8a1f2e3e3b7a",
                }
            },
            "variables": {"fetchRewardCampaigns": True},
        }
    ]
    async with session.post(url, headers=headers, json=payload) as r:
        if r.status != 200:
            return []
        data = await r.json()

    campaigns = []
    try:
        for entry in data:
            drop_campaigns = (
                entry.get("data", {})
                .get("currentUser", {})
                .get("dropCampaigns", []) or []
            )
            campaigns.extend(drop_campaigns)
    except (KeyError, TypeError):
        pass

    # Fallback: öffentlichen Endpunkt für aktive Kampagnen versuchen
    if not campaigns:
        campaigns = await fetch_campaigns_public(session, token)

    return campaigns


async def fetch_campaigns_public(session: aiohttp.ClientSession, token: str) -> list[dict]:
    """
    Fallback über die offizielle Helix-API.
    Gibt Drop-Entitlements zurück (erfordert User-Token),
    daher zeigen wir hier nur einen Platzhalter-Aufruf.
    """
    # Hinweis: /helix/drops/campaigns ist ein echter Endpunkt,
    # der aber nur mit User-Auth verfügbar ist.
    # Für einen reinen App-Bot nutzen wir den GQL-Weg oben.
    return []


# ── Embed bauen ───────────────────────────────────────────────────────────────

def format_date(iso_str: str | None) -> str:
    if not iso_str:
        return "–"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return f"<t:{int(dt.timestamp())}:f>"  # Discord-Timestamp
    except ValueError:
        return iso_str


def build_embed(campaign: dict) -> discord.Embed:
    name = campaign.get("name", "Unbekannte Kampagne")
    game = (campaign.get("game") or {}).get("name", "Unbekanntes Spiel")
    game_image = (campaign.get("game") or {}).get("boxArtURL", "")
    start = format_date(campaign.get("startAt"))
    end = format_date(campaign.get("endAt"))
    status = campaign.get("status", "ACTIVE")
    summary = campaign.get("summary", "")
    details_url = campaign.get("detailsURL", "")

    embed = discord.Embed(
        title=f"🎮 {name}",
        description=summary or "Neue Twitch-Drop-Kampagne verfügbar!",
        color=0x9146FF,  # Twitch-Lila
        url=details_url or "https://www.twitch.tv/drops/campaigns",
    )

    embed.add_field(name="🎯 Spiel", value=game, inline=True)
    embed.add_field(name="📅 Start", value=start, inline=True)
    embed.add_field(name="⏰ Ende", value=end, inline=True)

    # Belohnungen
    time_based = campaign.get("timeBasedDrops", []) or []
    reward_lines = []
    for drop in time_based:
        drop_name = drop.get("name", "")
        minutes = drop.get("requiredMinutesWatched", 0)
        rewards = drop.get("benefitEdges", []) or []
        reward_names = [
            (r.get("benefit") or {}).get("name", "")
            for r in rewards
            if (r.get("benefit") or {}).get("name")
        ]
        reward_str = ", ".join(reward_names) if reward_names else "–"
        if drop_name or reward_str != "–":
            reward_lines.append(
                f"**{drop_name or reward_str}** – {minutes} Min. zuschauen\n"
                f"↳ {reward_str if drop_name else '–'}"
            )

    if reward_lines:
        embed.add_field(
            name="🎁 Belohnungen",
            value="\n\n".join(reward_lines[:5]),  # max. 5 anzeigen
            inline=False,
        )

    if game_image:
        # BoxArt-URL hat Platzhalter {width}x{height}
        img_url = game_image.replace("{width}", "144").replace("{height}", "192")
        embed.set_thumbnail(url=img_url)

    embed.set_footer(
        text=f"Status: {status}  •  Twitch Drops",
        icon_url="https://static.twitchstatic.com/favicon/favicon-32x32.png",
    )
    embed.timestamp = datetime.now(timezone.utc)
    return embed


# ── Cache ─────────────────────────────────────────────────────────────────────

def load_cache() -> set:
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r") as f:
            return set(json.load(f))
    return set()


def save_cache(ids: set) -> None:
    with open(CACHE_FILE, "w") as f:
        json.dump(list(ids), f)


# ── Check-Task ────────────────────────────────────────────────────────────────

@tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
async def check_drops():
    global twitch_token, known_drop_ids

    channel = bot.get_channel(CHANNEL_ID)
    if channel is None:
        print(f"[WARN] Channel {CHANNEL_ID} nicht gefunden.")
        return

    async with aiohttp.ClientSession() as session:
        # Token erneuern wenn nötig
        if twitch_token is None:
            try:
                twitch_token = await get_twitch_token(session)
                print("[INFO] Twitch-Token erhalten.")
            except Exception as e:
                print(f"[ERROR] Token-Fehler: {e}")
                return

        campaigns = await fetch_drop_campaigns(session, twitch_token)

    print(f"[INFO] {len(campaigns)} Kampagne(n) abgerufen.")

    new_campaigns = []
    for c in campaigns:
        cid = c.get("id")
        if cid and cid not in known_drop_ids:
            # Nur aktive Kampagnen melden
            if c.get("status") in ("ACTIVE", "UPCOMING", None):
                new_campaigns.append(c)
                known_drop_ids.add(cid)

    if new_campaigns:
        save_cache(known_drop_ids)
        for campaign in new_campaigns:
            embed = build_embed(campaign)
            await channel.send(
                content="🔔 **Neue Twitch-Drop-Kampagne entdeckt!**",
                embed=embed,
            )
            await asyncio.sleep(1)  # Rate-Limit schonen
        print(f"[INFO] {len(new_campaigns)} neue Kampagne(n) gemeldet.")
    else:
        print("[INFO] Keine neuen Drops.")


@check_drops.before_loop
async def before_check():
    await bot.wait_until_ready()


# ── Bot-Events ────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    global known_drop_ids
    known_drop_ids = load_cache()
    print(f"[OK] Bot eingeloggt als {bot.user} (ID: {bot.user.id})")
    print(f"[OK] Prüfe alle {CHECK_INTERVAL_MINUTES} Minuten auf neue Drops.")
    check_drops.start()


# ── Slash-Commands ────────────────────────────────────────────────────────────

@bot.command(name="drops")
async def manual_check(ctx):
    """Manuell alle aktuellen Drop-Kampagnen abrufen."""
    await ctx.send("⏳ Prüfe Twitch-Drops...")
    async with aiohttp.ClientSession() as session:
        global twitch_token
        if twitch_token is None:
            twitch_token = await get_twitch_token(session)
        campaigns = await fetch_drop_campaigns(session, twitch_token)

    if not campaigns:
        await ctx.send("❌ Keine aktiven Drop-Kampagnen gefunden oder API nicht erreichbar.")
        return

    active = [c for c in campaigns if c.get("status") in ("ACTIVE", "UPCOMING", None)]
    if not active:
        await ctx.send("ℹ️ Keine aktiven/bevorstehenden Kampagnen gerade.")
        return

    await ctx.send(f"✅ **{len(active)} aktive Kampagne(n) gefunden:**")
    for campaign in active[:10]:  # max. 10 zeigen
        embed = build_embed(campaign)
        await ctx.send(embed=embed)
        await asyncio.sleep(0.5)


@bot.command(name="reset_drops")
@commands.has_permissions(administrator=True)
async def reset_cache(ctx):
    """Cache zurücksetzen – alle Drops werden beim nächsten Check erneut gemeldet."""
    global known_drop_ids
    known_drop_ids = set()
    save_cache(known_drop_ids)
    await ctx.send("✅ Drop-Cache wurde zurückgesetzt.")


# ── Start ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise ValueError("DISCORD_TOKEN fehlt in der .env-Datei!")
    if not TWITCH_CLIENT_ID or not TWITCH_CLIENT_SECRET:
        raise ValueError("TWITCH_CLIENT_ID oder TWITCH_CLIENT_SECRET fehlt!")
    bot.run(DISCORD_TOKEN)
