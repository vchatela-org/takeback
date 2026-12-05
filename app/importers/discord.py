"""Discord's data package ("package.zip", Settings > Data & Privacy > Request
all of my data).

Its folders are named in the account's language: "Account"/"Compte",
"Messages", "Servers"/"Serveurs", "Activity"/"Activité", "Ads"/"Publicités".
What is read:

- Account/user.json: the account (`discord_account`), whose name is the author
  of every message -- the package holds only the messages its owner SENT, none
  received, so the owner is declared rather than guessed.
- Messages/c<channel id>/{channel.json, messages.json}: one folder per channel
  or conversation, with Messages/index.json naming each one ("Message privé
  avec X", "général, Serveur", "Salon inconnu, Serveur"). An older package has
  messages.csv (ID, Timestamp, Contents, Attachments) instead of the JSON.
- Servers/index.json and Servers/<id>/{guild.json, channels.json}: the
  servers the account is in (`discord_server`), dated when it joined them.
- Account/user.json also lists the linked accounts (Steam, Twitch...), the
  friends, blocked accounts and requests (the Réseau tab's own item types),
  and the time each game ran (`discord_game`, its name found in the
  telemetry: user.json only has an application id).
- Ads/traits.json: what Discord's advertising infers (age group, games,
  genres, audiences), as `inference` items like LinkedIn's and Reddit's.
- Activity/*/events-*.json: telemetry, a JSON object per line and gigabytes
  of it, read line by line for a few event types only -- time in voice
  channels and calls (`discord_voice`, its length in milliseconds), app
  openings, reactions, bot commands, screen shares, logins.

Timestamps are UTC ("2024-02-10 14:27:24", the instant the message id itself
encodes; the telemetry's quoted inside its string), kept naive like every
other importer's.
"""
import csv
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from app.importers.base import BaseImporter, NormalizedItem
from app.importers.registry import register

_ACCOUNT_DIRS = ("account", "compte")
_SERVER_DIRS = ("servers", "serveurs")
_ACTIVITY_DIRS = ("activity", "activities", "activité", "activités")
_ADS_DIRS = ("ads", "publicités")
# The category LinkedIn's and Reddit's inferences go to.
INFERENCES = "Inférences"
_CHANNEL_DIR_RE = re.compile(r"^c?(\d{15,21})$")

# Messages/index.json names a conversation in the package's language.
_DM_RE = re.compile(r"^(?:Message privé avec|Direct Message with)\s+(?P<who>.+)$")
_UNKNOWN_RE = re.compile(r"^(?:Salon inconnu,\s*|Unknown channel in\s+)(?P<guild>.+)$")
_DISCRIMINATOR_RE = re.compile(r"#\d{1,4}$")

CHANNEL_TYPE_LABELS = {
    "DM": "Message privé",
    "GROUP_DM": "Groupe",
    "GUILD_TEXT": "Salon textuel",
    "GUILD_VOICE": "Salon vocal",
    "GUILD_NEWS": "Salon d'annonces",
    "GUILD_ANNOUNCEMENT": "Salon d'annonces",
    "PUBLIC_THREAD": "Fil",
    "PRIVATE_THREAD": "Fil privé",
    "GUILD_FORUM": "Forum",
}


def _norm(name: str) -> str:
    return name.strip().casefold()


def _child(parent: Path, names: Tuple[str, ...]) -> Optional[Path]:
    """A sub-folder of `parent` by any of its localized names, any case."""
    for path in parent.iterdir():
        if path.is_dir() and _norm(path.name) in names:
            return path
    return None


def find_package_root(root: Path) -> Optional[Path]:
    """The folder holding Messages/index.json next to Account/user.json --
    the extracted root itself, or one level down when the zip had a top
    folder."""
    for index in root.rglob("index.json"):
        if _norm(index.parent.name) != "messages" or len(index.relative_to(root).parts) > 3:
            continue
        base = index.parent.parent
        account = _child(base, _ACCOUNT_DIRS)
        if account is not None and (account / "user.json").is_file():
            return base
    return None


def parse_utc(text: Any) -> Optional[datetime]:
    """"2024-02-10 14:27:24", "2024-02-10T14:27:24.123+00:00", or the
    telemetry's quoted '"2024-02-10T14:27:24Z"': naive UTC."""
    if not isinstance(text, str) or not text.strip():
        return None
    value = text.strip().strip('"').replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _load(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _attachments(value: Any) -> List[str]:
    """The Attachments cell: links separated by spaces, or empty."""
    if not isinstance(value, str):
        return []
    return [part for part in value.split() if part.startswith("http")]


def _strip_discriminator(name: str) -> str:
    return _DISCRIMINATOR_RE.sub("", name.strip()) or name.strip()


def _people_by_id(channels: List[Tuple[str, Path, Dict[str, Any]]], index: Dict[str, Any],
                  owner_id: Optional[str]) -> Dict[str, str]:
    """User id -> name, from the private conversations: index.json names one
    after the other person, channel.json lists both ids. A group's members
    are only ids, named this way."""
    people: Dict[str, str] = {}
    for channel_id, _path, channel in channels:
        indexed = index.get(channel_id)
        dm = _DM_RE.match(indexed.strip()) if isinstance(indexed, str) else None
        if channel.get("type") != "DM" or not dm:
            continue
        others = [str(r) for r in channel.get("recipients") or [] if str(r) != str(owner_id)]
        if len(others) == 1:
            people[others[0]] = _strip_discriminator(dm.group("who"))
    # A name several people share is no name: Discord calls every deleted or
    # unreachable account "utilisateur(s) inconnu(s)".
    shared = {name for name, count in Counter(people.values()).items() if count > 1}
    return {user_id: name for user_id, name in people.items() if name not in shared}


def _unique_names(named: List[Tuple[str, str, Optional[str]]]) -> Dict[str, Tuple[str, Optional[str]]]:
    """channel id -> (name, server). Two channels that come out with the same
    name (five "utilisateur(s) inconnu(s)", two unnamed groups of the same
    people) stay two conversations: the second is numbered. "#General" and
    "#general" are two names already."""
    seen: Dict[str, int] = {}
    out: Dict[str, Tuple[str, Optional[str]]] = {}
    for channel_id, name, guild in named:
        key = name
        seen[key] = seen.get(key, 0) + 1
        out[channel_id] = (name if seen[key] == 1 else f"{name} ({seen[key]})", guild)
    return out


# -- telemetry (Activity/*/events-*.json) ---------------------------------

# The folders of Activity, in the order read. "analytics" holds everything
# the two others do (they are subsets, the same event_id), so they are only
# read when it is missing -- an account that opted out of analytics.
_EVENT_FOLDERS = ("analytics", "reporting", "tns", "modeling")
_EVENT_TYPE_RE = re.compile(r'"event_type"\s*:\s*"([^"]+)"')
_READ_EVENTS = {
    "leave_voice_channel", "app_opened", "add_reaction", "application_command_used",
    "video_stream_started", "login_successful", "guild_joined",
}
# Pairs naming a game or an application, wherever an event carries both.
_NAME_PAIRS = (
    ("game_id", "game_name"),
    ("application_id", "game_name"),
    ("application_id", "application_name"),
    ("client_heartbeat_current_game_id", "client_heartbeat_current_game_name"),
)
# A voice session longer than this is a client that never said it left.
_MAX_VOICE_MS = 24 * 3600 * 1000

OPENED_FROM_LABELS = {
    "launcher": "Icône de l'appli", "notification": "Notification", "deeplink": "Lien",
    "share": "Partage", "widget": "Widget", "background": "Arrière-plan",
}
RELATIONSHIP_TYPES = {
    # Discord's names, and the numbers an older package uses.
    "FRIEND": "friends", "1": "friends",
    "BLOCKED": "blocked_accounts", "2": "blocked_accounts",
    "PENDING_INCOMING": "received_friend_requests", "3": "received_friend_requests",
    "PENDING_OUTGOING": "sent_friend_requests", "4": "sent_friend_requests",
}


class _Telemetry:
    """What one pass over the event files yields: the events kept, by type,
    and the names of games and applications found along the way."""

    def __init__(self) -> None:
        self.events: Dict[str, List[Dict[str, Any]]] = {t: [] for t in _READ_EVENTS}
        self.app_names: Dict[str, str] = {}


def read_telemetry(activity_dir: Optional[Path]) -> _Telemetry:
    """Read Activity's events line by line -- gigabytes of them, never held
    in memory -- keeping only the few types this importer uses (and each
    event once: the folders repeat one another)."""
    out = _Telemetry()
    if activity_dir is None:
        return out
    folders = {_norm(p.name): p for p in activity_dir.iterdir() if p.is_dir()}
    if "analytics" in folders:
        chosen = [folders["analytics"]]
    else:
        chosen = [folders[name] for name in _EVENT_FOLDERS if name in folders]
    seen: set = set()
    for folder in chosen:
        for path in sorted(folder.glob("*.json")):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    match = _EVENT_TYPE_RE.search(line)
                    event_type = match.group(1) if match else None
                    wanted = event_type in _READ_EVENTS
                    names = "_name\"" in line and ("game" in line or "application_name" in line)
                    if not wanted and not names:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if names:
                        for id_key, name_key in _NAME_PAIRS:
                            app_id, name = event.get(id_key), event.get(name_key)
                            if app_id and isinstance(name, str) and name.strip() and name != "null":
                                out.app_names.setdefault(str(app_id), name.strip())
                    if wanted:
                        event_id = event.get("event_id")
                        if event_id in seen:
                            continue
                        if event_id:
                            seen.add(event_id)
                        out.events[event_type].append(event)
    return out


def _yes_no(value: Any) -> Optional[str]:
    return None if value is None else ("Oui" if value else "Non")


def _minutes(ms: float) -> float:
    return round(ms / 60000, 1)


@register
class DiscordImporter(BaseImporter):
    key = "discord"
    label = "Discord"
    owner_item_type = "discord_account"
    sent_messages_only = True
    type_labels = {
        "discord_account": "Compte",
        "discord_linked_account": "Compte lié",
        "discord_server": "Serveur",
        "discord_game": "Jeu",
        "discord_voice": "Session vocale",
        "discord_app_opened": "Ouverture de l'appli",
        "discord_reaction": "Réaction",
        "discord_command": "Commande de bot",
        "discord_stream": "Partage d'écran ou de caméra",
        "discord_login": "Connexion",
    }

    def detect(self, root: Path) -> bool:
        return find_package_root(root) is not None

    def parse(self, root: Path) -> Iterator[NormalizedItem]:
        base = find_package_root(root)
        if base is None:
            return
        account_dir = _child(base, _ACCOUNT_DIRS)
        user: Dict[str, Any] = {}
        if account_dir is not None and (account_dir / "user.json").is_file():
            try:
                loaded = _load(account_dir / "user.json")
                user = loaded if isinstance(loaded, dict) else {}
            except Exception:
                user = {}
        owner_id = str(user["id"]) if user.get("id") else None
        owner = user.get("global_name") or user.get("username")

        servers = self._read_servers(_child(base, _SERVER_DIRS))
        channels, index = self._read_channels(_child(base, ("messages",)))
        people = _people_by_id(channels, index, owner_id)
        names = _unique_names([
            (channel_id, *self._conversation_name(channel, index.get(channel_id), people, owner_id))
            for channel_id, _path, channel in channels
        ])
        telemetry = read_telemetry(_child(base, _ACTIVITY_DIRS))

        account = self._account(user)
        if account is not None:
            yield account
        yield from self._linked_accounts(user)
        yield from self._relationships(user)
        yield from self._servers(servers, owner_id, telemetry)
        yield from self._games(user, telemetry)
        yield from self._inferences(user, _child(base, _ADS_DIRS), telemetry)
        yield from self._messages(channels, names, owner)
        where = self._channel_names(names, servers)
        yield from self._voice(telemetry, where, servers)
        yield from self._opens(telemetry)
        yield from self._reactions(telemetry, where)
        yield from self._commands(telemetry)
        yield from self._streams(telemetry, where, servers)
        yield from self._logins(telemetry)

    # -- account ---------------------------------------------------------

    @staticmethod
    def _account(user: Dict[str, Any]) -> Optional[NormalizedItem]:
        name = user.get("global_name") or user.get("username")
        if not name:
            return None
        fields: Dict[str, Any] = {"Nom d'utilisateur": user.get("username")}
        if user.get("global_name"):
            fields["Nom affiché"] = user["global_name"]
        metadata = user.get("user_profile_metadata") if isinstance(user.get("user_profile_metadata"), dict) else {}
        if metadata.get("legacy_username"):
            fields["Ancien pseudo"] = metadata["legacy_username"]
        if isinstance(user.get("flags"), list) and user["flags"]:
            fields["Indicateurs"] = ", ".join(str(f) for f in user["flags"])
        for key, label in (("premium_started_at", "Nitro depuis"), ("boosting_started_at", "Boost depuis")):
            if metadata.get(key):
                fields[label] = metadata[key]
        if user.get("premium_until"):
            fields["Nitro jusqu'au"] = user["premium_until"]
        if isinstance(user.get("user_achievements"), list) and user["user_achievements"]:
            fields["Succès"] = len(user["user_achievements"])
        # Only the account's public identity: its e-mail, phone, date of
        # birth and last IP address stay out.
        return NormalizedItem(
            item_type="discord_account",
            category="account",
            title=name,
            fields={k: v for k, v in fields.items() if v not in (None, "")},
            raw={"id": user.get("id"), "username": user.get("username"), "global_name": user.get("global_name")},
        )

    @staticmethod
    def _linked_accounts(user: Dict[str, Any]) -> Iterator[NormalizedItem]:
        """Steam, Twitch, Spotify... linked to the account."""
        for connection in user.get("connections") or []:
            if not isinstance(connection, dict) or not connection.get("type"):
                continue
            service = str(connection["type"]).replace("_", " ").title()
            yield NormalizedItem(
                item_type="discord_linked_account",
                category="account",
                title=service,
                content=connection.get("name"),
                fields={k: v for k, v in {
                    "Compte": connection.get("name"),
                    "Vérifié": _yes_no(connection.get("verified")),
                    "Visible sur le profil": _yes_no(connection.get("visibility")),
                    "Montre l'activité": _yes_no(connection.get("show_activity")),
                    "Révoqué": "Oui" if connection.get("revoked") else None,
                }.items() if v not in (None, "")} or None,
                raw={"type": connection.get("type")},
            )

    @staticmethod
    def _relationships(user: Dict[str, Any]) -> Iterator[NormalizedItem]:
        """Friends, blocked accounts and pending requests -- the item types
        the Réseau tab already knows. Undated: the package doesn't say since
        when."""
        for relation in user.get("relationships") or []:
            if not isinstance(relation, dict):
                continue
            item_type = RELATIONSHIP_TYPES.get(str(relation.get("type")))
            person = relation.get("user") if isinstance(relation.get("user"), dict) else {}
            name = relation.get("nickname") or person.get("global_name") or person.get("username")
            if not item_type or not name:
                continue
            yield NormalizedItem(
                item_type=item_type,
                category="connections",
                title=name,
                fields={k: v for k, v in {
                    "Nom d'utilisateur": person.get("username"),
                    "Nom affiché": person.get("global_name"),
                    "Surnom donné": relation.get("nickname"),
                }.items() if v} or None,
                raw={"id": relation.get("id"), "type": relation.get("type")},
            )

    # -- servers ---------------------------------------------------------

    @staticmethod
    def _read_servers(servers_dir: Optional[Path]) -> Dict[str, Dict[str, Any]]:
        """server id -> {name, guild, channels}."""
        if servers_dir is None:
            return {}
        try:
            index = _load(servers_dir / "index.json")
        except Exception:
            index = {}
        if not isinstance(index, dict):
            index = {}
        out: Dict[str, Dict[str, Any]] = {}
        ids = set(index) | {p.name for p in servers_dir.iterdir() if p.is_dir() and p.name.isdigit()}
        for guild_id in sorted(ids):
            folder = servers_dir / guild_id
            guild: Dict[str, Any] = {}
            channels: List[Any] = []
            try:
                if (folder / "guild.json").is_file():
                    guild = _load(folder / "guild.json") or {}
                if (folder / "channels.json").is_file():
                    channels = _load(folder / "channels.json") or []
            except Exception:
                pass
            out[guild_id] = {
                "name": guild.get("name") or index.get(guild_id) or f"Serveur {guild_id}",
                "guild": guild if isinstance(guild, dict) else {},
                "channels": channels if isinstance(channels, list) else [],
            }
        return out

    @staticmethod
    def _servers(servers: Dict[str, Dict[str, Any]], owner_id: Optional[str],
                 telemetry: _Telemetry) -> Iterator[NormalizedItem]:
        """One item per server, dated when the account joined it (a
        "guild_joined" event: a server joined before telemetry began stays
        undated)."""
        joined: Dict[str, datetime] = {}
        for event in telemetry.events["guild_joined"]:
            ts = parse_utc(event.get("timestamp"))
            guild_id = str(event.get("guild_id") or "")
            if ts and guild_id and (guild_id not in joined or ts < joined[guild_id]):
                joined[guild_id] = ts
        for guild_id, server in servers.items():
            guild = server["guild"]
            fields: Dict[str, Any] = {}
            if server["channels"]:
                fields["Salons"] = len(server["channels"])
            if owner_id and guild.get("owner_id") and str(guild["owner_id"]) == str(owner_id):
                fields["Propriétaire"] = "Vous"
            if guild.get("preferred_locale"):
                fields["Langue"] = guild["preferred_locale"]
            yield NormalizedItem(
                item_type="discord_server",
                category="servers",
                timestamp=joined.get(guild_id),
                title=server["name"],
                content=server["name"],
                fields=fields or None,
                raw={"id": guild_id, "name": server["name"]},
            )

    # -- games -----------------------------------------------------------

    @staticmethod
    def _games(user: Dict[str, Any], telemetry: _Telemetry) -> Iterator[NormalizedItem]:
        """The time Discord saw each game running (user.json's
        user_activity_application_statistics, in seconds), dated by the
        last session. A game only has an application id there: its name
        comes from the telemetry, when an event named it."""
        for stat in user.get("user_activity_application_statistics") or []:
            if not isinstance(stat, dict) or not stat.get("application_id"):
                continue
            app_id = str(stat["application_id"])
            name = telemetry.app_names.get(app_id) or f"Application {app_id}"
            seconds = stat.get("total_duration") or 0
            fields: Dict[str, Any] = {"Temps de jeu (min)": round(seconds / 60, 1) if seconds else 0}
            first = parse_utc(stat.get("first_played_at"))
            if first:
                fields["Première partie"] = first.strftime("%Y-%m-%d")
            if stat.get("total_discord_sku_duration"):
                fields["Dont acheté sur Discord (min)"] = round(stat["total_discord_sku_duration"] / 60, 1)
            yield NormalizedItem(
                item_type="discord_game",
                category="games",
                timestamp=parse_utc(stat.get("last_played_at")),
                title=name,
                content=name,
                fields=fields,
                raw={"application_id": app_id},
            )

    # -- what Discord infers --------------------------------------------

    def _inferences(self, user: Dict[str, Any], ads_dir: Optional[Path],
                    telemetry: _Telemetry) -> Iterator[NormalizedItem]:
        """Ads/traits.json: the profile Discord's advertising keeps (age
        group, platform, genres, games, audiences), and the sponsored quests
        offered -- in the "Inférences" category LinkedIn's and Reddit's go to."""
        traits: Dict[str, Any] = {}
        quests: List[Any] = []
        if ads_dir is not None:
            try:
                if (ads_dir / "traits.json").is_file():
                    traits = _load(ads_dir / "traits.json") or {}
                if (ads_dir / "quests_user_status.json").is_file():
                    quests = _load(ads_dir / "quests_user_status.json") or []
            except Exception:
                pass

        def games(key: str) -> Optional[str]:
            ids = traits.get(key)
            if not isinstance(ids, list) or not ids:
                return None
            named = sorted({telemetry.app_names[str(i)] for i in ids if str(i) in telemetry.app_names})
            rest = len(ids) - len(named)
            return ", ".join(named) + (f" et {rest} autre(s)" if named and rest else "") if named else f"{len(ids)} jeu(x)"

        def names(key: str) -> Optional[str]:
            value = traits.get(key)
            return ", ".join(str(v) for v in value) if isinstance(value, list) and value else None

        rows = [
            ("Tranche d'âge", traits.get("age_group")),
            ("Âge déduit", user.get("predicted_age")),
            ("Genre déduit", user.get("predicted_gender")),
            ("Mineur", _yes_no(traits.get("is_underage"))),
            ("Plateforme principale (30 jours)", traits.get("primary_platform_l30")),
            ("Pays d'inscription", traits.get("reg_country_code")),
            ("Jeux (30 jours)", games("game_ids_l30")),
            ("Jeux (90 jours)", games("game_ids_l90")),
            ("Jeux (1 an)", games("game_ids_l365")),
            ("Jeux (2 ans)", games("game_ids_l730")),
            ("Genres de jeux (90 jours)", names("genre_names_l90")),
            ("Genres d'applis mobiles", names("mobile_genre_names")),
            ("Genres de films et séries", names("movie_and_tv_genre_names")),
            ("Genres musicaux", names("music_and_audio_genre_names")),
            ("Applis installées", names("mobile_apps_installed")),
            ("Audiences publicitaires", f"{len(traits['custom_audiences'])} audience(s)"
             if isinstance(traits.get("custom_audiences"), list) and traits["custom_audiences"] else None),
            ("Abonnement actif", _yes_no(traits.get("has_active_subscription"))),
        ]
        if isinstance(quests, list) and quests:
            started = sum(1 for q in quests if isinstance(q, dict) and q.get("enrolled_at"))
            done = sum(1 for q in quests if isinstance(q, dict) and q.get("completed_at"))
            rows.append(("Quêtes sponsorisées", f"{len(quests)} proposée(s), {started} commencée(s), {done} terminée(s)"))
        for title, value in rows:
            if value in (None, ""):
                continue
            yield NormalizedItem(
                item_type="inference", category=INFERENCES, title=title,
                fields={"Valeur": value, "Source": "Profil publicitaire de Discord"},
                raw={"trait": title},
            )

    # -- messages --------------------------------------------------------

    @staticmethod
    def _read_channels(messages_dir: Optional[Path]) -> Tuple[List[Tuple[str, Path, Dict[str, Any]]], Dict[str, Any]]:
        if messages_dir is None:
            return [], {}
        try:
            index = _load(messages_dir / "index.json")
        except Exception:
            index = {}
        channels: List[Tuple[str, Path, Dict[str, Any]]] = []
        for path in sorted(messages_dir.iterdir()):
            match = _CHANNEL_DIR_RE.match(path.name) if path.is_dir() else None
            if not match:
                continue
            channel: Dict[str, Any] = {}
            try:
                if (path / "channel.json").is_file():
                    channel = _load(path / "channel.json") or {}
            except Exception:
                channel = {}
            channels.append((match.group(1), path, channel if isinstance(channel, dict) else {}))
        return channels, index if isinstance(index, dict) else {}

    def _messages(self, channels: List[Tuple[str, Path, Dict[str, Any]]],
                  names: Dict[str, Tuple[str, Optional[str]]], owner: Optional[str]) -> Iterator[NormalizedItem]:
        for channel_id, folder, channel in channels:
            context, guild_name = names[channel_id]
            channel_type = channel.get("type")
            base_fields: Dict[str, Any] = {"Type": CHANNEL_TYPE_LABELS.get(str(channel_type), channel_type)}
            if guild_name:
                base_fields["Serveur"] = guild_name
            for message in self._read_messages(folder):
                timestamp = parse_utc(message.get("Timestamp"))
                content = message.get("Contents") or None
                links = _attachments(message.get("Attachments"))
                if not content and not links:
                    continue
                fields = dict(base_fields)
                if links:
                    fields["Pièces jointes"] = "\n".join(links)
                    if not content:
                        content = f"[{len(links)} pièce(s) jointe(s)]"
                yield NormalizedItem(
                    item_type="message",
                    category="messages",
                    timestamp=timestamp,
                    content=content,
                    author=owner,
                    context=context,
                    fields={k: v for k, v in fields.items() if v not in (None, "")} or None,
                    raw={"id": message.get("ID"), "channel_id": channel_id},
                )

    @staticmethod
    def _channel_names(names: Dict[str, Tuple[str, Optional[str]]],
                       servers: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
        """channel id -> the name a voice session or a reaction is shown
        under: the conversation's own, else "#salon (Serveur)" from the
        server's channel list."""
        where = {channel_id: name for channel_id, (name, _guild) in names.items()}
        for server in servers.values():
            for channel in server["channels"]:
                if isinstance(channel, dict) and channel.get("id") and channel.get("name"):
                    where.setdefault(str(channel["id"]), f"#{channel['name']} ({server['name']})")
        return where

    @staticmethod
    def _place(event: Dict[str, Any], where: Dict[str, str], servers: Dict[str, Dict[str, Any]],
               default: str) -> Tuple[str, Optional[str]]:
        """(where it happened, server name) for a telemetry event."""
        guild_id = str(event.get("guild_id") or "")
        server = servers.get(guild_id, {}).get("name") if guild_id else None
        channel_id = str(event.get("channel_id") or event.get("channel") or "")
        if channel_id in where:
            return where[channel_id], server
        if server:
            return f"Salon vocal ({server})", server
        if str(event.get("channel_type")) in ("1", "3"):
            return "Appel privé", None
        if guild_id:
            # A server left since: the package no longer lists it.
            return f"{default} (serveur quitté)", None
        return default, server

    # -- telemetry -------------------------------------------------------

    def _voice(self, telemetry: _Telemetry, where: Dict[str, str],
               servers: Dict[str, Dict[str, Any]]) -> Iterator[NormalizedItem]:
        """One item per time in a voice channel or a call, dated when it
        began: "leave_voice_channel" gives its length (milliseconds)."""
        for event in telemetry.events["leave_voice_channel"]:
            left = parse_utc(event.get("timestamp"))
            try:
                duration_ms = float(event.get("duration") or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            if left is None or duration_ms <= 0 or duration_ms > _MAX_VOICE_MS:
                continue
            place, server = self._place(event, where, servers, "Salon vocal")
            kind = "Appel privé" if str(event.get("channel_type")) in ("1", "3") else "Salon vocal"
            yield NormalizedItem(
                item_type="discord_voice",
                category="voice",
                timestamp=left - timedelta(milliseconds=duration_ms),
                title=place,
                content=place,
                context=place,
                fields={k: v for k, v in {
                    "Durée (min)": _minutes(duration_ms), "Type": kind, "Serveur": server,
                }.items() if v not in (None, "")},
                raw={"event_id": event.get("event_id")},
            )

    @staticmethod
    def _opens(telemetry: _Telemetry) -> Iterator[NormalizedItem]:
        for event in telemetry.events["app_opened"]:
            ts = parse_utc(event.get("timestamp"))
            if ts is None:
                continue
            device = event.get("os") or event.get("browser") or "Inconnu"
            opened_from = event.get("opened_from")
            yield NormalizedItem(
                item_type="discord_app_opened",
                category="usage",
                timestamp=ts,
                title=device,
                author=device,
                fields={k: v for k, v in {
                    "Appareil": device,
                    "Modèle": event.get("device"),
                    "Ouvert depuis": OPENED_FROM_LABELS.get(str(opened_from), opened_from),
                }.items() if v} or None,
                raw={"event_id": event.get("event_id")},
            )

    def _reactions(self, telemetry: _Telemetry, where: Dict[str, str]) -> Iterator[NormalizedItem]:
        for event in telemetry.events["add_reaction"]:
            ts, emoji = parse_utc(event.get("timestamp")), event.get("emoji_name")
            if ts is None or not emoji:
                continue
            place = where.get(str(event.get("channel_id") or ""))
            yield NormalizedItem(
                item_type="discord_reaction",
                category="usage",
                timestamp=ts,
                title=emoji,
                content=emoji,
                context=place,
                fields={"Emoji personnalisé": "Oui"} if event.get("emoji_id") else None,
                raw={"event_id": event.get("event_id")},
            )

    @staticmethod
    def _commands(telemetry: _Telemetry) -> Iterator[NormalizedItem]:
        for event in telemetry.events["application_command_used"]:
            ts, command = parse_utc(event.get("timestamp")), event.get("command_name")
            if ts is None or not command:
                continue
            app_id = str(event.get("application_id") or "")
            app = event.get("application_name") or telemetry.app_names.get(app_id)
            yield NormalizedItem(
                item_type="discord_command",
                category="usage",
                timestamp=ts,
                title=f"/{command}",
                content=f"/{command}",
                author=app,
                fields={"Bot": app} if app else None,
                raw={"event_id": event.get("event_id")},
            )

    def _streams(self, telemetry: _Telemetry, where: Dict[str, str],
                 servers: Dict[str, Dict[str, Any]]) -> Iterator[NormalizedItem]:
        for event in telemetry.events["video_stream_started"]:
            ts = parse_utc(event.get("timestamp"))
            if ts is None:
                continue
            place, server = self._place(event, where, servers, "Vocal")
            yield NormalizedItem(
                item_type="discord_stream",
                category="voice",
                timestamp=ts,
                title=place,
                context=place,
                fields={"Serveur": server} if server else None,
                raw={"event_id": event.get("event_id")},
            )

    @staticmethod
    def _logins(telemetry: _Telemetry) -> Iterator[NormalizedItem]:
        """Successful logins, by device -- without the IP address."""
        for event in telemetry.events["login_successful"]:
            ts = parse_utc(event.get("timestamp"))
            if ts is None:
                continue
            device = event.get("os") or event.get("browser") or "Inconnu"
            yield NormalizedItem(
                item_type="discord_login",
                category="account",
                timestamp=ts,
                title=device,
                fields={k: v for k, v in {"Appareil": device, "Client": event.get("browser")}.items() if v} or None,
                raw={"event_id": event.get("event_id")},
            )

    @staticmethod
    def _conversation_name(channel: Dict[str, Any], indexed: Any, people: Dict[str, str],
                           owner_id: Optional[str]) -> Tuple[str, Optional[str]]:
        """(conversation name, server name). A private conversation is named
        after the other person, a group after its name or else its members
        (as Discord shows it), a server channel "#salon (Serveur)"."""
        guild = channel.get("guild") if isinstance(channel.get("guild"), dict) else {}
        guild_name = guild.get("name")
        indexed = indexed.strip() if isinstance(indexed, str) and indexed.strip() != "None" else ""
        channel_type = channel.get("type")
        if indexed:
            dm = _DM_RE.match(indexed)
            if dm:
                return _strip_discriminator(dm.group("who")), None
            unknown = _UNKNOWN_RE.match(indexed)
            if unknown:
                guild_name = guild_name or unknown.group("guild").strip()
                return f"Salon inconnu ({guild_name})", guild_name
            if guild_name and indexed.endswith(", " + guild_name):
                return f"#{indexed[: -len(guild_name) - 2]} ({guild_name})", guild_name
            if ", " in indexed and channel_type not in ("DM", "GROUP_DM"):
                name, _, guild_part = indexed.rpartition(", ")
                return f"#{name} ({guild_part})", guild_name or guild_part
            return indexed, guild_name
        if channel.get("name"):
            name = channel["name"]
            return (f"#{name} ({guild_name})" if guild_name else name), guild_name
        if channel_type == "GROUP_DM":
            others = [str(r) for r in channel.get("recipients") or [] if str(r) != str(owner_id)]
            known = [people[r] for r in others if r in people]
            if known:
                rest = len(others) - len(known)
                return "Groupe : " + ", ".join(sorted(known)) + (f" et {rest} autre(s)" if rest else ""), None
            return f"Groupe de {len(others) + 1}", None
        return "Conversation", guild_name

    @staticmethod
    def _read_messages(folder: Path) -> Iterator[Dict[str, Any]]:
        if (folder / "messages.json").is_file():
            try:
                data = _load(folder / "messages.json")
            except Exception:
                return
            for message in data if isinstance(data, list) else []:
                if isinstance(message, dict):
                    yield message
        elif (folder / "messages.csv").is_file():
            with open(folder / "messages.csv", "r", encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    yield row


# -- anonymization (app/anonymize.py) -------------------------------------

# Discord's own vocabulary, never personal: telemetry event names, channel
# types, platforms, locales... kept so the anonymized copy still reads.
_KEEP_KEYS = {
    "event_type", "type", "channel_type", "message_type", "os", "os_version", "os_arch", "os_sdk_version",
    "browser", "browser_version", "device", "client_version", "client_build_number", "release_channel",
    "event_source", "location", "mode", "opened_from", "search_type", "source", "variant", "domain",
    "detected_locale", "system_locale", "rendered_locale", "chosen_locale", "primary_accepted_language",
    "accepted_languages", "accepted_languages_weighted", "client_app_state", "country_code", "time_zone",
    "flags", "region", "preferred_locale", "section", "schema_name", "maid_state", "primary_platform_l30",
    "age_group", "currency", "status", "settings_locale", "reg_country_code", "event_name", "platform",
    "uri_scheme", "emoji_unicode", "verified", "game_platform", "activity_type", "command_name", "emoji_name",
}
# Names of channels, servers and applications: replaced the same way
# everywhere, so Messages/index.json still matches guild.json.
# A game's name too: the same fake name for the same game, so an application
# id still finds its name in the telemetry.
_LABEL_KEYS = {"name", "game_name", "application_name", "overlay_game_name", "client_heartbeat_current_game_name"}
_PERSON_KEYS = {"username", "global_name", "display_name", "discriminator", "author_names", "nickname"}
_DATE_KEY_RE = re.compile(r"(^|_)(timestamp|ts)$|_at$|_until$|atms$|^_?day_(pt|utc)$|_date$", re.IGNORECASE)
# A number written as text is kept (a count, a duration) unless its key says
# it could be a postal code, a phone or card number, an address.
_SENSITIVE_NUMBER_HINTS = (
    "postal", "zip", "phone", "card", "last_4", "last4", "address", "iban", "account_number",
    "region_code",  # a French département, a US state: where the account is
)
_ATTACHMENTS_KEY = "attachments"
SNOWFLAKE_RE = re.compile(r"^\d{15,21}$")
NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")


def anonymization_kind(key: str, value: Any) -> Optional[str]:
    """How app/anonymize.py treats one value of a Discord package, beyond
    its generic JSON rule: "date", "keep", "snowflake" (an id, replaced the
    same way everywhere: folder names and index keys too), "number" (a count
    or a duration written as text), "attachments", "label", "person",
    "index_name" (a Messages/index.json entry) or None (the generic rule)."""
    name = (key or "").strip()
    lower = name.lower()
    if isinstance(value, bool) or value is None or value == "":
        return "keep"
    if _DATE_KEY_RE.search(lower) or lower in ("timestamp", "generated_at"):
        return "date"
    if lower in _KEEP_KEYS:
        return "keep"
    if isinstance(value, (int, str)) and SNOWFLAKE_RE.match(str(value)):
        return "snowflake"
    if lower == _ATTACHMENTS_KEY:
        return "attachments"
    if SNOWFLAKE_RE.match(name) and isinstance(value, str):
        return "keep" if value == "None" else "index_name"
    if lower in _PERSON_KEYS:
        return "person"
    if lower in _LABEL_KEYS:
        return "label"
    if isinstance(value, str) and NUMBER_RE.match(value) and not any(h in lower for h in _SENSITIVE_NUMBER_HINTS):
        return "number"
    return None


def index_name_parts(value: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Split a Messages/index.json name into its fixed wording and the names
    in it: returns (template, [(kind, name)]), the template holding "{0}",
    "{1}" where the names go, kind being "person" or "label"."""
    dm = _DM_RE.match(value)
    if dm:
        return value[: dm.start("who")] + "{0}", [("person", dm.group("who"))]
    unknown = _UNKNOWN_RE.match(value)
    if unknown:
        return value[: unknown.start("guild")] + "{0}", [("label", unknown.group("guild"))]
    if ", " in value:
        channel, _, guild = value.rpartition(", ")
        return "{0}, {1}", [("label", channel), ("label", guild)]
    return "{0}", [("label", value)]
