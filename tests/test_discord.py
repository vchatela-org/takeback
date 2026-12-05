"""Discord's data package: detection whatever its language, the conversations
and their names, the telemetry read line by line (voice, openings,
reactions, bot commands, game names), the inferences, the anonymized copy
and the pages built on it."""
import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import anonymize, importers, platforms, stats  # noqa: E402
from app.importers import discord  # noqa: E402

OWNER_ID = "111111111111111111"
ALICE_ID = "222222222222222222"
BOB_ID = "333333333333333333"
GHOST_ID = "444444444444444444"
GUILD_ID = "555555555555555555"
LEFT_GUILD_ID = "566666666666666666"
DM_ALICE = "600000000000000001"
DM_BOB = "600000000000000002"
GROUP = "600000000000000003"
GENERAL = "600000000000000004"
UNKNOWN_1 = "600000000000000005"
UNKNOWN_2 = "600000000000000006"
GHOST_DM_1 = "600000000000000007"
GHOST_DM_2 = "600000000000000008"
OLD_CSV = "600000000000000009"
VOICE_CHANNEL = "600000000000000010"
GAME_ID = "700000000000000001"
UNNAMED_GAME_ID = "700000000000000002"
BOT_ID = "800000000000000001"


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _event(event_type: str, event_id: str, timestamp: str, **fields) -> str:
    # The telemetry quotes its timestamps inside the string.
    return json.dumps({"event_type": event_type, "event_id": event_id, "user_id": OWNER_ID,
                       "timestamp": f'"{timestamp}"', "city": "Villesecrète", **fields})


def write_export(root: Path, account_dir: str = "Compte", servers_dir: str = "Serveurs",
                 activity_dir: str = "Activité", ads_dir: str = "Publicités") -> Path:
    _write(root / account_dir / "user.json", {
        "id": OWNER_ID, "username": "moi.pseudo", "global_name": "Moi Exemple",
        "email": "moi@example.org", "phone": "+33 6 12 34 56 78", "ip": "203.0.113.9",
        "date_of_birth": "1990-01-01", "flags": ["USED_DESKTOP_CLIENT"],
        "predicted_age": None, "predicted_gender": None,
        "connections": [{"type": "steam", "id": "765", "name": "SteamMoi", "visibility": 1, "verified": True,
                         "show_activity": True, "revoked": False}],
        "relationships": [
            {"id": ALICE_ID, "type": "FRIEND", "nickname": None,
             "user": {"id": ALICE_ID, "username": "alice.x", "global_name": "Alice Amie"}},
            {"id": BOB_ID, "type": "BLOCKED", "nickname": None,
             "user": {"id": BOB_ID, "username": "bob.y", "global_name": None}},
            {"id": GHOST_ID, "type": "PENDING_OUTGOING", "nickname": "Surnom Fantôme",
             "user": {"id": GHOST_ID, "username": "ghost.z", "global_name": None}},
        ],
        "user_activity_application_statistics": [
            {"application_id": GAME_ID, "last_played_at": "2025-03-01T20:00:00+00:00", "first_played_at": None,
             "total_duration": 7200, "total_discord_sku_duration": 0},
            {"application_id": UNNAMED_GAME_ID, "last_played_at": "2024-01-01T20:00:00+00:00",
             "first_played_at": "2023-12-01T20:00:00+00:00", "total_duration": 600, "total_discord_sku_duration": 0},
        ],
        "user_profile_metadata": {"legacy_username": "Moi#1234"},
        "settings": {"settings": {"favoriteGifs": {"gifs": {"https://tenor.com/view/secret-gif-123": {"format": 1}}}}},
    })
    msgs = root / "Messages"
    _write(msgs / "index.json", {
        DM_ALICE: "Message privé avec Alice Amie",
        DM_BOB: "Message privé avec bob.y#0",
        GROUP: "None",
        GENERAL: "général, Serveur Test",
        UNKNOWN_1: "Salon inconnu, Serveur Test",
        UNKNOWN_2: "Salon inconnu, Serveur Test",
        GHOST_DM_1: "Message privé avec Participant(e) inconnu(e)",
        GHOST_DM_2: "Message privé avec Participant(e) inconnu(e)",
        OLD_CSV: "Message privé avec Carol Ancienne",
    })
    channels = {
        DM_ALICE: {"id": DM_ALICE, "type": "DM", "recipients": [OWNER_ID, ALICE_ID]},
        DM_BOB: {"id": DM_BOB, "type": "DM", "recipients": [OWNER_ID, BOB_ID]},
        GROUP: {"id": GROUP, "type": "GROUP_DM", "recipients": [OWNER_ID, ALICE_ID, BOB_ID, "999999999999999999"]},
        GENERAL: {"id": GENERAL, "type": "GUILD_TEXT", "name": "général",
                  "guild": {"id": GUILD_ID, "name": "Serveur Test"}},
        UNKNOWN_1: {"id": UNKNOWN_1, "type": "GUILD_TEXT"},
        UNKNOWN_2: {"id": UNKNOWN_2, "type": "GUILD_TEXT"},
        GHOST_DM_1: {"id": GHOST_DM_1, "type": "DM", "recipients": [OWNER_ID, "910000000000000001"]},
        GHOST_DM_2: {"id": GHOST_DM_2, "type": "DM", "recipients": [OWNER_ID, "910000000000000002"]},
        OLD_CSV: {"id": OLD_CSV, "type": "DM", "recipients": [OWNER_ID, "920000000000000001"]},
    }
    for channel_id, channel in channels.items():
        _write(msgs / f"c{channel_id}" / "channel.json", channel)
    messages = {
        DM_ALICE: [
            {"ID": 1001, "Timestamp": "2024-02-10 14:27:24", "Contents": "Salut Alice", "Attachments": ""},
            {"ID": 1002, "Timestamp": "2024-02-10 14:30:00", "Contents": "",
             "Attachments": "https://cdn.discordapp.com/attachments/600000000000000001/1/photo.png?ex=1"},
            {"ID": 1003, "Timestamp": "2024-02-10 14:31:00", "Contents": "", "Attachments": ""},
        ],
        DM_BOB: [{"ID": 1004, "Timestamp": "2024-03-01 09:00:00", "Contents": "Bonjour Bob", "Attachments": ""}],
        GROUP: [{"ID": 1005, "Timestamp": "2024-03-02 10:00:00", "Contents": "Coucou le groupe", "Attachments": ""}],
        GENERAL: [{"ID": 1006, "Timestamp": "2024-03-03 11:00:00", "Contents": "Message public", "Attachments": ""}],
        UNKNOWN_1: [{"ID": 1007, "Timestamp": "2024-03-04 12:00:00", "Contents": "Ici", "Attachments": ""}],
        UNKNOWN_2: [{"ID": 1008, "Timestamp": "2024-03-05 12:00:00", "Contents": "Là", "Attachments": ""}],
        GHOST_DM_1: [{"ID": 1009, "Timestamp": "2024-03-06 12:00:00", "Contents": "Fantôme 1", "Attachments": ""}],
        GHOST_DM_2: [{"ID": 1010, "Timestamp": "2024-03-07 12:00:00", "Contents": "Fantôme 2", "Attachments": ""}],
    }
    for channel_id, rows in messages.items():
        _write(msgs / f"c{channel_id}" / "messages.json", rows)
    # An older package: messages.csv instead of messages.json.
    (msgs / f"c{OLD_CSV}" / "messages.csv").write_text(
        "ID,Timestamp,Contents,Attachments\n1011,2019-05-01 08:00:00.123000+00:00,Vieux message,\n", encoding="utf-8")

    servers = root / servers_dir
    _write(servers / "index.json", {GUILD_ID: "Serveur Test"})
    _write(servers / GUILD_ID / "guild.json", {"id": GUILD_ID, "name": "Serveur Test", "owner_id": OWNER_ID,
                                               "preferred_locale": "fr"})
    _write(servers / GUILD_ID / "channels.json", [
        {"id": GENERAL, "type": 0, "name": "général"},
        {"id": VOICE_CHANNEL, "type": 2, "name": "Vocal"},
    ])

    _write(root / ads_dir / "traits.json", {
        "age_group": "25_34", "primary_platform_l30": "android", "reg_country_code": "FR",
        "reg_region_code": "31", "game_ids_l30": [GAME_ID, UNNAMED_GAME_ID], "is_underage": False,
        "music_and_audio_genre_names": ["Rock"], "custom_audiences": ["1", "2"],
    })
    _write(root / ads_dir / "quests_user_status.json", [
        {"quest_id": "1", "enrolled_at": "2025-01-01T00:00:00+00:00", "completed_at": None},
        {"quest_id": "2", "enrolled_at": None, "completed_at": None},
    ])

    events = [
        # A voice session: left at 20:30 after 30 minutes (milliseconds).
        _event("join_voice_channel", "e1", "2025-03-01T20:00:00Z", channel_id=VOICE_CHANNEL, guild_id=GUILD_ID,
               channel_type="2"),
        _event("leave_voice_channel", "e2", "2025-03-01T20:30:00Z", channel_id=VOICE_CHANNEL, guild_id=GUILD_ID,
               channel_type="2", duration="1800000"),
        # A private call in the DM with Alice, 10 minutes.
        _event("leave_voice_channel", "e3", "2025-03-02T21:10:00.500Z", channel_id=DM_ALICE, channel_type="1",
               duration="600000"),
        # A server left since, and a connection that lasted no time at all.
        _event("leave_voice_channel", "e4", "2025-03-03T21:10:00Z", channel_id="1", guild_id=LEFT_GUILD_ID,
               channel_type="2", duration="60000"),
        _event("leave_voice_channel", "e5", "2025-03-03T22:00:00Z", channel_id=VOICE_CHANNEL, guild_id=GUILD_ID,
               channel_type="2", duration="0"),
        _event("app_opened", "e6", "2025-03-04T08:15:00Z", os="Android", device="Pixel", opened_from="notification"),
        _event("app_opened", "e7", "2025-03-04T09:15:00Z", os="iOS", opened_from="launcher"),
        _event("add_reaction", "e8", "2025-03-05T10:00:00Z", channel_id=GENERAL, emoji_name="😆", emoji_id=None),
        _event("application_command_used", "e9", "2025-03-05T11:00:00Z", command_name="imagine",
               application_id=BOT_ID),
        _event("video_stream_started", "e10", "2025-03-01T20:05:00Z", channel_id=VOICE_CHANNEL, guild_id=GUILD_ID),
        _event("login_successful", "e11", "2025-03-06T07:00:00Z", os="Windows", browser="Discord Client",
               ip="203.0.113.9"),
        _event("guild_joined", "e12", "2023-06-01T12:00:00Z", guild_id=GUILD_ID),
        # Names a game and a bot from their ids.
        _event("launch_game", "e13", "2025-03-01T19:00:00Z", game_id=GAME_ID, game_name="Jeu Exemple"),
        _event("client_heartbeat", "e14", "2025-03-01T19:30:00Z", application_id=BOT_ID,
               application_name="Bot Exemple"),
        _event("ad_decision_stage_decision", "e15", "2025-03-01T19:30:00Z"),
    ]
    activity = root / activity_dir
    (activity / "analytics").mkdir(parents=True, exist_ok=True)
    (activity / "analytics" / "events-2025-00000-of-00001.json").write_text("\n".join(events) + "\n",
                                                                             encoding="utf-8")
    # "reporting" repeats analytics: never read when analytics is there.
    (activity / "reporting").mkdir(parents=True, exist_ok=True)
    (activity / "reporting" / "events-2025-00000-of-00001.json").write_text(
        events[1] + "\n" + _event("app_opened", "only-in-reporting", "2025-03-04T10:00:00Z", os="Android") + "\n",
        encoding="utf-8")
    (root / "README.txt").write_text("Bienvenue dans ton paquet de données Discord !", encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def export(tmp_path_factory) -> Path:
    return write_export(tmp_path_factory.mktemp("discord-export"))


@pytest.fixture(scope="module")
def items(export):
    return list(discord.DiscordImporter().parse(export))


def by_type(items, item_type):
    return [i for i in items if i.item_type == item_type]


def test_detects_the_package_in_french_in_english_and_inside_a_top_folder(tmp_path, export):
    assert importers.detect(export).key == "discord"
    english = write_export(tmp_path / "package" / "inner", account_dir="Account", servers_dir="Servers",
                           activity_dir="Activity", ads_dir="Ads")
    assert importers.detect(tmp_path / "package").key == "discord"
    parsed = list(discord.DiscordImporter().parse(tmp_path / "package"))
    assert by_type(parsed, "discord_voice") and by_type(parsed, "inference") and by_type(parsed, "discord_server")
    assert english.is_dir()


def test_not_detected_without_the_account(tmp_path):
    _write(tmp_path / "Messages" / "index.json", {})
    assert discord.find_package_root(tmp_path) is None


def test_messages_are_the_owners_named_by_conversation(items):
    messages = by_type(items, "message")
    assert {m.author for m in messages} == {"Moi Exemple"}
    contexts = Counter(m.context for m in messages)
    assert contexts["Alice Amie"] == 2  # the empty message is left out, the attachment one kept
    assert contexts["bob.y"] == 1  # discriminator dropped
    assert contexts["#général (Serveur Test)"] == 1
    # An unnamed group, named after the members known from private
    # conversations, plus the ones that are not.
    assert contexts["Groupe : Alice Amie, bob.y et 1 autre(s)"] == 1
    # Two unknown channels, two "Participant(e) inconnu(e)": four
    # conversations, not two.
    assert contexts["Salon inconnu (Serveur Test)"] == 1 and contexts["Salon inconnu (Serveur Test) (2)"] == 1
    assert contexts["Participant(e) inconnu(e)"] == 1 and contexts["Participant(e) inconnu(e) (2)"] == 1
    assert contexts["Carol Ancienne"] == 1


def test_message_dates_attachments_and_old_csv(items):
    messages = {m.content: m for m in by_type(items, "message")}
    assert messages["Salut Alice"].timestamp == datetime(2024, 2, 10, 14, 27, 24)
    photo = messages["[1 pièce(s) jointe(s)]"]
    assert photo.fields["Pièces jointes"].startswith("https://cdn.discordapp.com/attachments/")
    assert messages["Vieux message"].timestamp == datetime(2019, 5, 1, 8, 0, 0, 123000)
    assert messages["Message public"].fields == {"Type": "Salon textuel", "Serveur": "Serveur Test"}


def test_account_linked_accounts_and_relationships(items):
    account = by_type(items, "discord_account")[0]
    assert account.title == "Moi Exemple" and account.fields["Ancien pseudo"] == "Moi#1234"
    flat = json.dumps([i.fields for i in items] + [i.raw for i in items], ensure_ascii=False, default=str)
    for private in ("moi@example.org", "+33 6 12 34 56 78", "203.0.113.9", "1990-01-01", "Villesecrète"):
        assert private not in flat
    assert [(i.title, i.content) for i in by_type(items, "discord_linked_account")] == [("Steam", "SteamMoi")]
    assert [i.title for i in by_type(items, "friends")] == ["Alice Amie"]
    assert [i.title for i in by_type(items, "blocked_accounts")] == ["bob.y"]
    assert [i.title for i in by_type(items, "sent_friend_requests")] == ["Surnom Fantôme"]
    assert {i.category for i in items if i.item_type in ("friends", "blocked_accounts")} == {"connections"}


def test_servers_dated_when_joined(items):
    server = by_type(items, "discord_server")[0]
    assert server.title == "Serveur Test" and server.timestamp == datetime(2023, 6, 1, 12, 0)
    assert server.fields == {"Salons": 2, "Propriétaire": "Vous", "Langue": "fr"}


def test_games_named_from_the_telemetry(items):
    games = {g.title: g for g in by_type(items, "discord_game")}
    assert set(games) == {"Jeu Exemple", f"Application {UNNAMED_GAME_ID}"}
    assert games["Jeu Exemple"].fields["Temps de jeu (min)"] == 120
    assert games["Jeu Exemple"].timestamp == datetime(2025, 3, 1, 20, 0)
    assert games[f"Application {UNNAMED_GAME_ID}"].fields["Première partie"] == "2023-12-01"


def test_voice_sessions_start_when_they_began(items):
    voice = sorted(by_type(items, "discord_voice"), key=lambda v: v.timestamp)
    assert [(v.timestamp, v.context, v.fields["Durée (min)"], v.fields["Type"]) for v in voice] == [
        (datetime(2025, 3, 1, 20, 0), "#Vocal (Serveur Test)", 30.0, "Salon vocal"),
        (datetime(2025, 3, 2, 21, 0, 0, 500000), "Alice Amie", 10.0, "Appel privé"),
        (datetime(2025, 3, 3, 21, 9), "Salon vocal (serveur quitté)", 1.0, "Salon vocal"),
    ]
    assert by_type(items, "discord_stream")[0].context == "#Vocal (Serveur Test)"


def test_other_telemetry_read_once(items):
    opens = by_type(items, "discord_app_opened")
    # The event only in "reporting" is not read: analytics is there.
    assert sorted(o.author for o in opens) == ["Android", "iOS"]
    assert {o.fields.get("Ouvert depuis") for o in opens} == {"Notification", "Icône de l'appli"}
    reaction = by_type(items, "discord_reaction")[0]
    assert (reaction.title, reaction.context) == ("😆", "#général (Serveur Test)")
    command = by_type(items, "discord_command")[0]
    assert (command.title, command.author) == ("/imagine", "Bot Exemple")
    login = by_type(items, "discord_login")[0]
    assert login.fields == {"Appareil": "Windows", "Client": "Discord Client"}


def test_reporting_is_read_when_analytics_is_missing(tmp_path):
    root = write_export(tmp_path / "x")
    analytics = root / "Activité" / "analytics"
    for path in analytics.iterdir():
        path.unlink()
    analytics.rmdir()
    telemetry = discord.read_telemetry(root / "Activité")
    assert [e["event_id"] for e in telemetry.events["app_opened"]] == ["only-in-reporting"]
    assert len(telemetry.events["leave_voice_channel"]) == 1


def test_inferences(items):
    inferences = {i.title: i.fields["Valeur"] for i in by_type(items, "inference")}
    assert inferences["Tranche d'âge"] == "25_34"
    assert inferences["Jeux (30 jours)"] == "Jeu Exemple et 1 autre(s)"
    assert inferences["Genres musicaux"] == "Rock"
    assert inferences["Audiences publicitaires"] == "2 audience(s)"
    assert inferences["Mineur"] == "Non"
    assert inferences["Quêtes sponsorisées"] == "2 proposée(s), 1 commencée(s), 0 terminée(s)"
    assert "Âge déduit" not in inferences  # null in the package
    assert {i.category for i in by_type(items, "inference")} == {"Inférences"}


def test_views_and_platform():
    types = {"message", "discord_game", "discord_voice", "friends"}
    keys = [v.key for v in platforms.available_views(types)]
    assert "gaming" in keys and "messaging" in keys and "network" in keys
    assert platforms.get("discord").label == "Discord" and importers.get("discord").sent_messages_only


def test_voice_dashboard_and_rankings(items):
    def row(item):
        return (0, item.timestamp, item.item_type, item.context, item.content, json.dumps(item.fields))
    voice = [row(v) for v in by_type(items, "discord_voice")]
    dashboard = stats.build_voice_dashboard(voice, "month")
    assert round(dashboard["total_minutes"]) == 41 and dashboard["call_minutes"] == 10
    assert [s["label"] for s in dashboard["series"]] == ["Salons vocaux", "Appels privés"]
    places = stats.build_voice_ranking(voice)
    assert places[0]["label"] == "#Vocal (Serveur Test)" and places[0]["minutes"] == 30
    games = stats.build_game_ranking([row(g) for g in by_type(items, "discord_game")])
    assert [g["label"] for g in games] == ["Jeu Exemple", f"Application {UNNAMED_GAME_ID}"]


def test_anonymized_copy_reads_the_same_and_hides_the_person(export, tmp_path):
    dest = tmp_path / "anon.zip"
    assert anonymize.anonymize_export(export, dest, source_key="discord") == []
    with zipfile.ZipFile(dest) as zf:
        zf.extractall(tmp_path / "anon")
        text = "\n".join(zf.read(n).decode("utf-8", "replace") for n in zf.namelist() if n.endswith(".json"))
        names = "\n".join(zf.namelist())
    for private in ("moi.pseudo", "Moi Exemple", "moi@example.org", "Alice Amie", "Serveur Test", "Salut Alice",
                    "SteamMoi", "Villesecrète", "203.0.113.9", "secret-gif", "Jeu Exemple", OWNER_ID, ALICE_ID,
                    GUILD_ID, DM_ALICE):
        assert private not in text and private not in names, private
    # Discord's vocabulary and the shape of the dates stay.
    assert '"event_type": "leave_voice_channel"' in text and '"type": "GROUP_DM"' in text
    assert '"duration": "1800000"' in text and '"Attachments": ""' in text
    original = list(discord.DiscordImporter().parse(export))
    again = list(discord.DiscordImporter().parse(tmp_path / "anon"))
    assert Counter(i.item_type for i in again) == Counter(i.item_type for i in original)
    assert len({m.context for m in by_type(again, "message")}) == len({m.context for m in by_type(original, "message")})
    # Still joined: the call is in the DM's conversation, the game has a name.
    calls = [v for v in by_type(again, "discord_voice") if v.fields["Type"] == "Appel privé"]
    dm_names = {m.context for m in by_type(again, "message")}
    assert calls[0].context in dm_names
    assert sum(1 for g in by_type(again, "discord_game") if not g.title.startswith("Application ")) == 1
    # Timestamps written back in their own shape.
    assert all(m.timestamp is not None for m in by_type(again, "message"))


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from app import processing
    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import ImportBatch, ImportStatus

    root = write_export(tmp_path_factory.mktemp("discord-pages"))
    Base.metadata.create_all(engine)
    db = SessionLocal()
    batch = ImportBatch(original_filename="package.zip", status=ImportStatus.parsing)
    db.add(batch)
    db.commit()
    processing._detect_and_parse(db, batch, root)
    db.close()
    with TestClient(app) as c:
        yield c


def test_pages_render(client):
    for path in ("/p/discord", "/p/discord/gaming", "/p/discord/gaming?date_from=2030-01-01",
                 "/p/discord/messaging", "/p/discord/conversations", "/p/discord/network", "/p/discord/activity",
                 "/browse?source=discord"):
        assert client.get(path).status_code == 200, path
    gaming = client.get("/p/discord/gaming").text
    assert "Jeu Exemple" in gaming and "#Vocal (Serveur Test)" in gaming and "/imagine" in gaming
    messaging = client.get("/p/discord/messaging").text
    assert "ne contient que les messages que vous avez envoyés" in messaging
    assert "Délai de réponse" not in messaging
    friends = client.get("/p/discord/network/panel", params={"group": "members", "role": "friends"}).text
    assert "Alice Amie" in friends
