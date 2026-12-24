"""What a malformed or unusual export must not do: end the whole import on one
bad row, lose dates or files silently, or shift a time by its zone. Every
export below is made up."""
import json
import os
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import func

from app import influx_export, processing
from app.config import settings
from app.database import Base, SessionLocal, engine, new_batch_upload
from app.importers import utils, xlsx
from app.importers.amazon import AmazonImporter, _parse_amount
from app.importers.discord import DiscordImporter
from app.importers.google_takeout import GoogleTakeoutImporter
from app.importers.instagram import InstagramImporter
from app.importers.netflix import NetflixImporter
from app.importers.seazon import SeazonImporter
from app.importers.uber import UberImporter
from app.importers.utils import resolve_media_uri
from app.models import ImportBatch, ImportStatus, Item


@pytest.fixture
def db():
    Base.metadata.create_all(engine)
    session = SessionLocal()
    before = session.query(func.max(ImportBatch.id)).scalar() or 0
    yield session
    # The database is shared by the whole run: leave none of this data to it.
    session.rollback()
    session.query(Item).filter(Item.batch_id > before).delete()
    session.commit()
    session.close()


def write(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return root


def run_import(db, files):
    """The whole pipeline, from the uploaded zip: (batch, its items)."""
    batch = ImportBatch(original_filename="export.zip", status=ImportStatus.pending)
    db.add(batch)
    db.commit()
    upload = new_batch_upload(batch.id)
    with zipfile.ZipFile(upload, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content if isinstance(content, (str, bytes)) else json.dumps(content))
    processing.process_import(batch.id, [upload])
    db.expire_all()
    return db.get(ImportBatch, batch.id), db.query(Item).filter(Item.batch_id == batch.id).order_by(Item.id).all()


# -- one bad row must not end the import ------------------------------------

ORDERS_HEADER = "Order ID,Order Date,Product Name,Total Amount,Currency\n"


def test_amazon_row_with_more_cells_than_the_header(tmp_path):
    write(tmp_path, {"Your Orders/Order History.csv": (
        ORDERS_HEADER
        + "1-1,2025-01-02T10:00:00Z,Lamp,10.00,EUR\n"
        + "1-2,2025-01-03T10:00:00Z,Cable, black,5.00,EUR\n"  # an unquoted comma
        + "1-3,2025-01-04T10:00:00Z,Chair,20.00,EUR\n"
    )})
    items = list(AmazonImporter().parse(tmp_path))
    assert [i.context for i in items] == ["1-1", "1-2", "1-3"]


def test_amazon_order_dated_with_and_without_a_time(tmp_path):
    write(tmp_path, {"Your Orders/Order History.csv": (
        ORDERS_HEADER + "1-1,2025-01-02T10:00:00Z,Lamp,10.00,EUR\n" + "1-1,2025-01-02,Bulb,2.00,EUR\n"
    )})
    assert len(list(AmazonImporter().parse(tmp_path))) == 2


def test_a_lone_surrogate_does_not_end_the_import(db):
    # Half an emoji, cut by the platform: valid JSON, not valid UTF-8.
    message = '{"sender_name": "Jane Doe", "timestamp_ms": 1735732800000, "content": "cut \\ud83d"}'
    after = '{"sender_name": "Jane Doe", "timestamp_ms": 1735732860000, "content": "after"}'
    batch, items = run_import(db, {
        "your_instagram_activity/messages/inbox/jane/message_1.json":
            f'{{"title": "Jane Doe", "messages": [{message}, {after}]}}',
    })
    assert batch.status == ImportStatus.done, batch.error_message
    assert [i.content for i in items] == ["cut \ufffd", "after"]


def test_discord_csv_with_a_byte_that_is_not_utf8(tmp_path):
    folder = "Messages/c123456789012345678"
    write(tmp_path, {
        "Account/user.json": {"id": "1", "username": "jane"},
        "Messages/index.json": {"123456789012345678": "general, Example"},
        f"{folder}/channel.json": {"id": "123456789012345678", "type": "GUILD_TEXT"},
        f"{folder}/messages.csv": b"ID,Timestamp,Contents,Attachments\n"
                                  b"1,2025-01-02 10:00:00,caf\xe9,\n2,2025-01-02 10:01:00,after,\n",
    })
    messages = [i for i in DiscordImporter().parse(tmp_path) if i.item_type == "message"]
    assert [m.content for m in messages] == ["caf\ufffd", "after"]


def test_csv_line_holding_only_separators(tmp_path):
    """More commas than columns and nothing between them."""
    write(tmp_path / "uber", {"Uber Data/Rider/rider_lifetime_trips-0.csv": (
        "city_name,request_timestamp_utc,status\nExampleville,2025-01-02 10:00:00 +0000 UTC,completed\n,,,,\n"
    )})
    assert len(list(UberImporter().parse(tmp_path / "uber"))) == 1
    write(tmp_path / "netflix", {"CONTENT_INTERACTION/SearchHistory.csv": (
        "Profile Name,Query Typed,Utc Timestamp\nJane,example,2025-01-02 10:00:00\n,,,,\n"
    )})
    assert len(list(NetflixImporter().parse(tmp_path / "netflix"))) == 1


# -- nothing lost in silence -------------------------------------------------

def test_instagram_records_dated_by_their_time_field(tmp_path):
    """Comments, searches and logins: the date is only in the "Time" entry of
    string_map_data, which has no value of its own."""
    write(tmp_path, {"your_instagram_activity/comments/post_comments_1.json": [{
        "media_list_data": [{"uri": ""}],
        "string_map_data": {
            "Comment": {"value": "Nice"}, "Media Owner": {"value": "example_account"},
            "Time": {"timestamp": 1735732800},
        },
    }]})
    [item] = InstagramImporter().parse(tmp_path)
    assert item.timestamp == datetime.fromtimestamp(1735732800)
    assert item.fields == {"Comment": "Nice", "Media Owner": "example_account"}


def test_instagram_field_names_are_readable(tmp_path):
    """Meta writes the names of the fields the same broken way as the values."""
    broken = "Créé le".encode("utf8").decode("latin1")
    write(tmp_path, {"your_instagram_activity/account/profile_changes.json": [
        {"title": "x", "string_map_data": {broken: {"value": "hier"}}},
    ]})
    [item] = InstagramImporter().parse(tmp_path)
    assert item.fields == {"Créé le": "hier"}


@pytest.mark.parametrize("extension", ["json", "html"])
@pytest.mark.parametrize("name", ["MonActivité", "Mon activité"])
def test_google_french_activity_file(tmp_path, name, extension):
    content = [{"header": "YouTube", "title": "Vous avez regardé Example", "time": "2025-01-02T10:00:00Z"}]
    if extension == "html":
        content = ('<div class="outer-cell"><p class="mdl-typography--title">YouTube</p>'
                   '<div class="content-cell mdl-typography--body-1">Vous avez regardé Example<br>'
                   '2 janv. 2025, 10:00:00 UTC</div></div>')
    write(tmp_path, {f"Takeout/Mon activité/YouTube/{name}.{extension}": content})
    assert len(list(GoogleTakeoutImporter().parse(tmp_path))) == 1


@pytest.mark.parametrize("photo, sidecar", [
    ("IMG_1.jpg", "IMG_1.jpg.supplemental-metadata.json"),
    # Takeout caps a file name's length: the suffix is what gets cut.
    ("EXAMPLE_20250102_100000000.jpg", "EXAMPLE_20250102_100000000.jpg.supplemental-me.json"),
    ("A_NAME_THAT_ALMOST_FILLS_THE_LIMIT_12345.jpg", "A_NAME_THAT_ALMOST_FILLS_THE_LIMIT_12345.jpg.s.json"),
])
def test_google_photo_sidecar_with_a_shortened_name(tmp_path, photo, sidecar):
    album = "Takeout/Google Photos/Example"
    write(tmp_path, {
        f"{album}/{photo}": b"x",
        f"{album}/{sidecar}": {"title": photo, "photoTakenTime": {"timestamp": "1735732800"}},
        f"{album}/settings.json": {"title": "not a photo"},
    })
    [item] = GoogleTakeoutImporter().parse(tmp_path)
    assert (item.item_type, item.title, len(item.media)) == ("photo", photo, 1)


def test_google_second_photo_of_the_same_name(tmp_path):
    """"photo.jpg" twice in one album: the second is "photo(1).jpg", its
    sidecar "photo.jpg.supplemental-metadata(1).json"."""
    album = "Takeout/Google Photos/Example"
    write(tmp_path, {
        f"{album}/photo.jpg": b"1", f"{album}/photo(1).jpg": b"2",
        f"{album}/photo.jpg.supplemental-metadata.json": {"title": "photo.jpg"},
        f"{album}/photo.jpg.supplemental-metadata(1).json": {"title": "photo.jpg"},
    })
    items = list(GoogleTakeoutImporter().parse(tmp_path))
    assert sorted(path for i in items for path, _ in i.media) == [f"{album}/photo(1).jpg", f"{album}/photo.jpg"]


def test_seazon_export_inside_a_folder(tmp_path):
    session = {"session_id": "s1", "created_at": "2025-01-02T10:00:00Z", "created_with": {"action": "login"}}
    write(tmp_path, {"export/seazon_session.json": [session]})
    importer = SeazonImporter()
    assert importer.detect(tmp_path)
    assert [i.item_type for i in importer.parse(tmp_path)] == ["login"]


# -- amounts, attachments, cells -----------------------------------------------

@pytest.mark.parametrize("text, amount", [
    ("12,34", 12.34), ("-12,5", -12.5), ("1.234,56", 1234.56), ("1,234.56", 1234.56), ("1,234", 1234.0),
    ("1,234,567", 1234567.0), ("12.34", 12.34), ("0,5", 0.5), ("Not Available", None), ("", None),
])
def test_amazon_amounts(text, amount):
    assert _parse_amount(text) == amount


def test_a_link_is_not_matched_with_a_local_file_of_the_same_name(tmp_path):
    write(tmp_path, {"media/image.gif": b"x"})
    assert resolve_media_uri(tmp_path, "https://example.com/a/image.gif") is None
    assert resolve_media_uri(tmp_path, "elsewhere/image.gif") == "media/image.gif"


def test_missing_attachments_do_not_walk_the_tree_each_time(tmp_path, monkeypatch):
    """An export uploaded without some of its parts names thousands of files
    that are not there."""
    write(tmp_path, {"media/here.jpg": b"x"})
    walks = []
    walk = os.walk
    monkeypatch.setattr(utils.os, "walk", lambda top: walks.append(top) or walk(top))
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: walks.append(pattern) or iter(()))
    utils.forget_media_paths()
    for n in range(50):
        assert resolve_media_uri(tmp_path, f"photos/missing_{n}.jpg") is None
    assert resolve_media_uri(tmp_path, "photos/here.jpg") == "media/here.jpg"
    assert len(walks) == 1


def test_workbook_cell_past_the_last_column(tmp_path):
    path = tmp_path / "aliexpress.xlsx"
    path.write_bytes(xlsx.write_workbook({"Sheet": [["a", "b"]]}))
    with zipfile.ZipFile(path) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    sheet = "xl/worksheets/sheet1.xml"
    parts[sheet] = parts[sheet].replace(b'r="B1"', b'r="AAAAA1"')
    with zipfile.ZipFile(path, "w") as target:
        for name, content in parts.items():
            target.writestr(name, content)
    assert xlsx.read_sheets(path) == {"Sheet": [["a"]]}


# -- times -------------------------------------------------------------------

def test_a_time_with_an_offset_is_stored_in_utc(db):
    _batch, items = run_import(db, {"Your Orders/Order History.csv": (
        ORDERS_HEADER + "1-1,2025-01-02T10:00:00+02:00,Lamp,10.00,EUR\n" + "1-2,2025-01-02T10:00:00Z,Bulb,1.00,EUR\n"
    )})
    assert [i.timestamp for i in items] == [datetime(2025, 1, 2, 8), datetime(2025, 1, 2, 10)]


def test_uber_local_times_reach_influxdb_as_the_right_instant(db, monkeypatch):
    """Uber writes a ride's time on the city's clock: 20:40 in summer is
    18:40 UTC, and its local hour is 20."""
    monkeypatch.setattr(settings, "influxdb_tz", "Europe/Paris")
    run_import(db, {"Uber Data/Rider/rider_lifetime_trips-0.csv": (
        "city_name,currency_code,product_type_name,request_timestamp_utc,request_timestamp_local,"
        "begintrip_timestamp_local,status,is_completed,original_fare_local\n"
        "Exampleville,EUR,UberX,2025-07-01 18:35:00 +0000 UTC,2025-07-01 20:35:00,2025-07-01 20:40:00,"
        "completed,true,12.00\n"
    )})
    [line] = [line for _db, line in influx_export.export(db, ["uber"], "purchase")]
    assert line.endswith(f" {int(datetime.fromisoformat('2025-07-01T18:40:00+00:00').timestamp())}")
    assert "local_hour=20i" in line
