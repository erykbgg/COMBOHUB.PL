import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw.strip()) if raw and raw.strip() else default


CLIENT_ID = _env_int("CLIENT_ID", 1585999306421305347)
MAIN_GUILD_ID = _env_int("MAIN_GUILD_ID", 1583117304697458823)
MEDIA_GUILD_ID = _env_int("MEDIA_GUILD_ID", 1581458094205181964)

ASSETS_DIR = os.path.dirname(os.path.abspath(__file__))
LOGO_FILE = os.path.join(ASSETS_DIR, "logo.jpg")
BANNER_FILE = os.path.join(ASSETS_DIR, "baner.jpg")

ROLE_CEO = 1583122261450432685
ROLE_VCEO = 1583122808677081200
ROLE_DEV = 1583940414979973343
ROLE_HEADADMIN = 1583123252023267518
ROLE_ADMIN = 1583123869722742794
ROLE_JUNIOR_ADMIN = 1583124264511340714
ROLE_MEDIA_MANAGER = 1584242094040678400
ROLE_MOD = 1583125547188359268
ROLE_JUNIOR_MOD = 1583125830278844476
ROLE_HELPER = 1583125949220651168
ROLE_TEST_HELPER = 1583126112198721586
ROLE_TICKET_STAR = 1583220498597154986
ROLE_STAFF_MAIN = 1583136977937764422

ROLE_PLAYER = _env_int("ROLE_PLAYER", 1583159953537892434)

STAFF_STAT_VIEWERS = {ROLE_CEO, ROLE_VCEO, ROLE_HEADADMIN}
STAFF_TICKET_CLAIMERS = {
    ROLE_CEO, ROLE_VCEO, ROLE_DEV, ROLE_HEADADMIN, ROLE_ADMIN,
    ROLE_JUNIOR_ADMIN, ROLE_MEDIA_MANAGER, ROLE_MOD, ROLE_JUNIOR_MOD,
    ROLE_HELPER, ROLE_TEST_HELPER, ROLE_TICKET_STAR, ROLE_STAFF_MAIN,
}

CH_VERIFY = 1583120012497912000
CH_WELCOME = 1583119952901050448
CH_RESULTS = 1583120853787345018
CH_CHANGES = 1583120590561218702
CH_SUGGESTIONS = 1583132558559019048
CH_TICKET_PANEL = 1583133767160299693
CH_TOP_ADMIN = 1583253531371249774
CH_LOGS_GENERAL = 1585246921344290918
CH_LOGS_TICKET = 1585247152291192853
CH_PHOTOS = _env_int("CH_PHOTOS", 1586691735948501033)
CH_GIF_PHOTOS = _env_int("CH_GIF_PHOTOS", 1587114420486537368)

IMAGE_EXEMPT_CHANNELS: set[int] = {1587114420486537368}

GIF_LINK_PATTERNS = (
    "tenor.com/view/",
    "media.tenor.com/",
    "giphy.com/gifs/",
    "media.giphy.com/",
    "i.giphy.com/",
    ".gif",
)

TICKET_ALLOWED_LINK_DOMAINS = (
    "medal.tv",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "streamable.com",
    "imgur.com",
    "i.imgur.com",
    "gyazo.com",
    "prnt.sc",
    "discord.com",
    "discordapp.com",
)

LOG_MESSAGE_CREATE = os.getenv("LOG_MESSAGE_CREATE", "false").lower() in ("1", "true", "yes", "tak")
LOG_AUDIT_STREAM = os.getenv("LOG_AUDIT_STREAM", "true").lower() in ("1", "true", "yes", "tak")
LOG_PING_EVENTS = os.getenv("LOG_PING_EVENTS", "true").lower() in ("1", "true", "yes", "tak")

SYNC_INTERVAL_MINUTES = _env_int("SYNC_INTERVAL_MINUTES", 1)

CAT_ADMIN_STATS = 1583252768339271818
CAT_CLOSED_TICKETS = _env_int("CAT_CLOSED_TICKETS", 1588671047069335705)
TICKET_CLOSE_DELAY_HOURS = _env_int("TICKET_CLOSE_DELAY_HOURS", 12)
MAX_TICKETS_PER_USER = _env_int("MAX_TICKETS_PER_USER", _env_int("MAX_OPEN_TICKETS_PER_USER", 2))
MAX_OPEN_TICKETS_PER_USER = MAX_TICKETS_PER_USER

# Motyw wizualny ComboHub.pl (embedy ticketów)
BRAND_NAME = "COMBOHUB.PL"
TICKET_COLOR_OPEN = 0x8B5CF6     # fiolet ComboHub (oczekuje)
TICKET_COLOR_CLAIMED = 0x3B82F6  # niebieski (przejęty)
TICKET_COLOR_CLOSED = 0xEF4444   # czerwony (zamknięty, czeka na usunięcie)

TICKET_CATEGORIES = {
    "unban": ("Niesłuszny ban", "Zostałeś niesłusznie zbanowany?", "⚖️", 1583228919316746271),
    "report": ("Zgłoś gracza", "Pewien gracz wydaje ci się podejrzany?", "🚨", 1583229693434273952),
    "backup": ("Backup", "Chcesz otrzymać backup'a?", "📦", 1583229749432684574),
    "recruitment": ("Rekrutacja", "2 etap rekrutacji / Pytania / Podanie", "📋", 1585011415138435332),
    "password": ("Problem z hasłem / logowaniem", "Zgłoś problem związany z logowaniem", "🔑", 1583229826309820547),
    "payment": ("Problem z zakupem / płatnością", "Masz problem z płatnością lub zakupem?", "💳", 1583229903774552246),
    "bug": ("Pytanie / Błąd", "Masz pytanie lub znalazłeś błąd na serwerze?", "🐛", 1583229933235216464),
    "other": ("Inne", "Inna sprawa wymagająca pomocy administratora", "💬", 1583229994254082079),
}

ROLE_MEDIA_PLAYER = _env_int("ROLE_MEDIA_PLAYER", 1583779858331340840)
ROLE_MEDIA_MINI = _env_int("ROLE_MEDIA_MINI", 1583490950934569000)
ROLE_MEDIA_MAIN = _env_int("ROLE_MEDIA_MAIN", 1583490913156473053)
ROLE_MEDIA_CREATOR = _env_int("ROLE_MEDIA_CREATOR", 1583490785670594712)
ROLE_MEDIA_STAFF = _env_int("ROLE_MEDIA_STAFF", 1581458826060894261)

CH_MEDIA_PANEL = 1581461805530742934
CH_MEDIA_CHANGELOG = 1583519167770787960

MEDIA_STAGES = [
    ("Rekrutacja", 1581475322358923364, None),
    ("Mini Media", 1581645798255493240, ROLE_MEDIA_MINI),
    ("Media", 1581645819386400798, ROLE_MEDIA_MAIN),
    ("Twórca", 1581645868900028538, ROLE_MEDIA_CREATOR),
]

BANNED_WORDS = [
    "kurwa", "kurwie", "kurwo", "kurwy", "kurwą", "kurew", "kurewski", "kurwiszon",
    "chuj", "chuja", "chuje", "chuju", "chujem", "chujowy", "chujnia",
    "huja", "huje", "huju", "hujem",
    "pierdol", "pierdole", "pierdoli", "pierdolę", "pierdolić", "pierdolić cię",
    "spierdalaj", "spierdalać", "wypierdalaj", "wypierdalać", "odpierdol", "napierdalać",
    "jebac", "jebać", "jebać cię", "jebany", "jebana", "jebane", "jebani", "jebią", "zjeb", "pojeb", "wyjeb",
    "cwel", "cwele", "cwelu", "cwelów",
    "nigger", "nigga", "niggaz", "czarnuch",
    "cipa", "cipę", "cipka", "pizda", "pizdy", "pizdę", "suka", "suki", "szmata", "szmaty", "dziwka", "dziwki",
    "pedal", "pedał", "pedały", "faggot",
]

BANNED_DOMAINS = [
    "http://", "https://", "www.", "discord.gg/", "discord.com/invite/", "discordapp.com/invite/",
    ".pl", ".com", ".net", ".org", ".gg", ".xyz", ".info", ".biz", ".io", ".co", ".me", ".tv",
    ".cc", ".tk", ".ml", ".ga", ".cf", ".gq", ".pw", ".top", ".site", ".online", ".store", ".shop",
    ".live", ".stream", ".ly", ".gl", ".be", ".to", ".fm", ".am", ".eu", ".de", ".uk", ".us",
    ".ru", ".cn", ".jp", ".kr", ".br", ".fr", ".es", ".it", ".nl", ".cz", ".sk", ".ua", ".ro",
    "bit.ly", "tinyurl.com", "cutt.ly", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "adf.ly",
    "rebrand.ly", "shorturl.at", "rb.gy", "linktr.ee", "steamcommunity.com", "roblox.com",
    "youtube.com", "youtu.be", "tiktok.com", "twitch.tv", "instagram.com", "facebook.com", "x.com",
    "twitter.com", "kick.com", "medal.tv", "streamable.com", "imgur.com", "gyazo.com", "prnt.sc",
    "mediafire.com", "mega.nz", "drive.google.com", "dropbox.com", "github.com",
]

MEDIA_REQUIREMENTS_TEXT = (
    "**@Twórca** — min. 2000 wyświetleń (TikTok/Shorts) lub min. 20 stałych widzów na streamach.\n"
    "**@Media** — min. 1000 wyświetleń (TikTok/Shorts) lub min. 15 stałych widzów na streamach.\n"
    "**@Mini Media** — min. 500 wyświetleń (TikTok/Shorts) lub min. 10 stałych widzów na streamach.\n"
    "❗️ **UWAGA:** Przy dużym zaangażowaniu możliwe awanse nawet bez pełnego minimum."
)


@dataclass
class StaffPointRules:
    msg_norm_pct: int = 2
    msg_points: int = 4
    close_norm_pct: int = 6
    close_points: int = 10


RULES = StaffPointRules()
