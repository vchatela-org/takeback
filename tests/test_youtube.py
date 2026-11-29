"""YouTube and YouTube Music in a Google Takeout: songs told apart from
videos, YouTube's own folder (history, playlists, library, subscriptions,
comments), the Musique tab. Invented data, in the shapes of a real French
export."""
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import platforms, stats  # noqa: E402
from app.importers.google_takeout import (  # noqa: E402
    GoogleTakeoutImporter, artist_of, is_music_play, video_id_of,
)

NBSP = "\xa0"
YT = f"YouTube{NBSP}et{NBSP}YouTube{NBSP}Music"


def _entry(header, sentence, vid, title, channel, when, music=False, details=None):
    host = "music.youtube.com" if music else "www.youtube.com"
    channel_line = f'<a href="https://www.youtube.com/channel/c">{channel}</a><br>' if channel else ""
    return (
        '<div class="outer-cell mdl-cell mdl-cell--12-col mdl-shadow--2dp"><div class="mdl-grid">'
        f'<div class="header-cell mdl-cell mdl-cell--12-col"><p class="mdl-typography--title">{header}<br></p></div>'
        '<div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1">'
        f'{sentence} <a href="https://{host}/watch?v={vid}">{title}</a><br>{channel_line}{when}<br></div>'
        '<div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1 mdl-typography--text-right"></div>'
        f'<div class="content-cell mdl-cell mdl-cell--12-col mdl-typography--caption"><b>Produits{NBSP}:</b><br>'
        '&emsp;YouTube<br>'
        + (f'<b>Informations détaillées{NBSP}:</b><br>&emsp;{details}<br>' if details else '')
        + '</div></div></div>'
    )


HISTORY = [
    _entry(f"YouTube{NBSP}Music", "Vous avez regardé", "song0000001", "Chanson du matin", "Les Exemples - Topic",
           "12 mars 2026, 08:00:00 CET", music=True),
    _entry(f"YouTube{NBSP}Music", "Vous avez regardé", "song0000002", "Deuxième chanson", "Les Exemples - Topic",
           "12 mars 2026, 08:03:00 CET", music=True),
    # A song's "- Topic" video played from the YouTube app: music too.
    _entry("YouTube", "Vous avez regardé", "song0000001", "Chanson du matin", "Les Exemples - Topic",
           "12 mars 2026, 21:00:00 CET"),
    _entry("YouTube", "Vous avez regardé", "vide0000001", "Un tuto vélo", "Atelier Démo",
           "13 mars 2026, 18:30:00 CET"),
    # An ad: no channel, "Des annonces Google" among its details.
    _entry("YouTube", "Vous avez regardé", "pub00000001", "Offre de rentrée", None,
           "13 mars 2026, 18:29:00 CET", details="Des annonces Google"),
]


def _csv(path, header, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")


def _write_export(root, my_activity):
    takeout = root / "Takeout"
    page = '<html><body><div class="mdl-grid">' + "".join(HISTORY) + "</div></body></html>"
    if my_activity:
        folder = takeout / "Mon activité" / "YouTube"
        folder.mkdir(parents=True)
        (folder / "MonActivité.html").write_text(page, encoding="utf-8")
    yt = takeout / YT
    (yt / "historique").mkdir(parents=True)
    (yt / "historique" / "watch-history.html").write_text(page, encoding="utf-8")
    _csv(yt / "music (library and uploads)" / "music library songs.csv",
         "ID vidéo,Song Title,Album Title,Artist Name 1,Artist Name 2,Artist Name 3",
         "song0000002,Deuxième chanson,Album Démo,Les Exemples,Invité Démo,")
    _csv(yt / "playlists" / "Vidéos de Favorite Tracks.csv",
         "ID vidéo,Code temporel de création de la vidéo de la playlist",
         "song0000001,2026-03-12T09:00:00+00:00", "jamaisvu001,2026-03-14T09:00:00+00:00")
    _csv(yt / "playlists" / "playlists.csv", "ID de la playlist,Titre (d'origine) de la playlist", "PL1,Favorite Tracks")
    _csv(yt / "abonnements" / "abonnements.csv", "ID des chaînes,URL des chaînes,Titres des chaînes",
         "UC1,http://www.youtube.com/channel/UC1,Atelier Démo")
    _csv(yt / "commentaires" / "commentaires.csv",
         "ID du commentaire,ID de la chaîne,Code temporel de création du commentaire,Prix,ID vidéo,Texte du commentaire",
         'Ug1,UCmoi,2016-06-09T21:18:58.144+00:00,0,vide0000001,"{""text"":""Super ""},{""text"":""tuto !""}"')
    _csv(yt / "chaînes" / "chaîne.csv", "ID de la chaîne,Titre de la chaîne (d'origine)", "UCmoi,Mon Nom")
    return root


def _parse(root):
    return list(GoogleTakeoutImporter().parse(root))


@pytest.fixture(scope="module")
def items(tmp_path_factory):
    return _parse(_write_export(tmp_path_factory.mktemp("yt"), my_activity=True))


def _of(items, item_type):
    return [i for i in items if i.item_type == item_type]


def test_helpers():
    assert artist_of("Some Artist - Topic") == "Some Artist" and artist_of("Atelier Démo") == "Atelier Démo"
    assert video_id_of("https://music.youtube.com/watch?v=abc123DEF_-") == "abc123DEF_-"
    assert video_id_of("https://www.youtube.com/watch?v=abc123DEF_-") == "abc123DEF_-"
    assert video_id_of("https://youtu.be/abc123DEF_-") == "abc123DEF_-"
    assert video_id_of("https://example.com/watch?v=abc123DEF_-") is None
    # the host must be youtube.com itself or a subdomain, not a look-alike
    assert video_id_of("https://notyoutube.com/watch?v=abc123DEF_-") is None
    assert video_id_of("https://youtube.com.evil.example/watch?v=abc123DEF_-") is None
    assert video_id_of("https://fakeyoutu.be/abc123DEF_-") is None
    assert is_music_play(f"YouTube{NBSP}Music", None, None)
    assert is_music_play("YouTube", "https://music.youtube.com/watch?v=x", None)
    assert not is_music_play("YouTube", "https://www.youtube.com/watch?v=x", "Atelier Démo")


def test_songs_are_music_and_videos_stay_videos(items):
    plays = _of(items, "music_played")
    assert len(plays) == 3  # My Activity only: watch-history repeats it
    assert {p.category for p in plays} == {"Musique"}
    assert [v.title for v in _of(items, "video_watched")] == ["Un tuto vélo"]
    assert [a.title for a in _of(items, "video_ad")] == ["Offre de rentrée"]
    first = next(p for p in plays if p.title == "Chanson du matin")
    assert first.author == "Les Exemples"
    assert first.fields["Chaîne"] == "Les Exemples - Topic" and first.fields["Titre"] == "Chanson du matin"


def test_library_gives_a_play_its_album_and_artists(items):
    second = next(p for p in _of(items, "music_played") if p.title == "Deuxième chanson")
    assert second.fields["Album"] == "Album Démo"
    (song,) = _of(items, "music_library_song")
    assert (song.title, song.author, song.fields["Artistes"]) == ("Deuxième chanson", "Les Exemples",
                                                                   "Les Exemples, Invité Démo")


def test_watch_history_read_when_my_activity_is_missing(tmp_path):
    items = _parse(_write_export(tmp_path, my_activity=False))
    assert len(_of(items, "music_played")) == 3 and len(_of(items, "video_watched")) == 1


def test_playlists_subscriptions_and_comments(items):
    entries = _of(items, "playlist_entry")
    assert {(e.context, e.title, e.category) for e in entries} == {
        ("Favorite Tracks", "Chanson du matin", "Musique"),
        ("Favorite Tracks", "jamaisvu001", "Vidéos & TV"),  # never played here: only its id
    }
    (sub,) = _of(items, "youtube_subscription")
    assert sub.title == "Atelier Démo"
    (comment,) = _of(items, "youtube_comment")
    assert comment.content == "Super tuto !" and comment.title == "Un tuto vélo"
    assert "UCmoi" not in json.dumps(comment.raw)  # the account's own channel id stays out
    # The channel's own settings (its owner's name) are not imported.
    assert not any("Mon Nom" in json.dumps(i.raw, ensure_ascii=False) for i in items)


def _row(id_, ts, title, artist):
    return (id_, ts, "music_played", "YouTube", f"Vous avez regardé {title}",
            json.dumps({"Titre": title, "Artiste": artist}))


ROWS = [
    _row(1, datetime(2026, 3, 12, 8, 0), "A", "X"),
    _row(2, datetime(2026, 3, 12, 8, 3), "B", "X"),
    _row(3, datetime(2026, 3, 12, 21, 0), "A", "X"),
    _row(4, datetime(2026, 4, 1, 10, 0), "Intro", "Y"),
    _row(5, None, "Intro", "Z"),
]


def test_minutes_estimated_from_the_gap_to_the_next_play():
    minutes = stats.music_minutes(ROWS)
    assert minutes == {1: 3.0, 2: stats.MUSIC_TYPICAL_TRACK_MIN, 3: stats.MUSIC_TYPICAL_TRACK_MIN,
                       4: stats.MUSIC_TYPICAL_TRACK_MIN}


def test_dashboard_and_rankings():
    axis = stats.build_music_dashboard(ROWS, "month")
    assert axis["plays_series"][0]["data"] == [3, 1]
    assert (axis["total_plays"], axis["artist_count"]) == (5, 3)
    artists = stats.build_music_ranking(ROWS, "artist")
    assert [(a["label"], a["plays"]) for a in artists] == [("X", 3), ("Y", 1), ("Z", 1)]
    songs = stats.build_music_ranking(ROWS, "song")
    # Two artists' "Intro" are two songs.
    assert [(s["label"], s["artist"], s["plays"]) for s in songs] == [
        ("A", "X", 2), ("B", "X", 1), ("Intro", "Y", 1), ("Intro", "Z", 1)]
    assert sum(map(sum, stats.build_music_heatmap(ROWS))) == 4


def test_music_tab_offered_for_plays_or_a_library():
    keys = lambda types: [v.key for v in platforms.available_views(types)]  # noqa: E731
    assert "music" in keys(["music_played"]) and "music" in keys(["music_library_song"])
    assert "music" not in keys(["video_watched"])


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from app import processing
    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import ImportBatch, ImportStatus

    root = _write_export(tmp_path_factory.mktemp("yt-app"), my_activity=True)
    Base.metadata.create_all(engine)
    db = SessionLocal()
    batch = ImportBatch(original_filename="takeout.zip", status=ImportStatus.parsing)
    db.add(batch)
    db.commit()
    processing._detect_and_parse(db, batch, root)
    db.close()
    return TestClient(app)


def test_music_page(client):
    assert 'href="/p/google/music"' in client.get("/p/google").text
    html = client.get("/p/google/music").text
    for text in ("Artistes les plus écoutés", "Les Exemples", "Chanson du matin", "Favorite Tracks",
                 "Bibliothèque musicale", "Album Démo"):
        assert text in html
    panel = client.get("/p/google/panel", params={"item_type": "music_played", "author": "Les Exemples"}).text
    assert "Chanson du matin" in panel


def test_video_tab_counts_youtube_views_without_a_duration(client):
    html = client.get("/p/google").text
    assert 'href="/p/google/video"' in html
    html = client.get("/p/google/video").text
    assert "Chaînes les plus regardées" in html and "Atelier Démo" in html
    assert "Un tuto vélo" in html and "Vous avez regardé" not in html
    assert "Temps de visionnage" not in html  # YouTube records none
    assert "Chanson du matin" not in html  # songs are on the Musique tab


def test_video_titles_strip_google_sentence():
    rows = [(1, datetime(2026, 3, 13, 18, 30), "video_watched", "YouTube", "Vous avez regardé Un tuto",
             json.dumps({"Chaîne": "Atelier Démo"}))]
    assert [t["label"] for t in stats.build_video_titles(rows)] == ["Un tuto"]
    assert stats.build_video_dashboard(rows, "month")["has_minutes"] is False
    assert stats.build_video_channels(rows) == [{"label": "Atelier Démo", "views": 1,
                                                 "last": datetime(2026, 3, 13, 18, 30)}]
