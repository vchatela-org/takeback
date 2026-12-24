"""Two exports of one account, taken some time apart: a record both hold is
counted once, although something around it changed in between (a thread
renamed, a tip added, an IP address no longer given...). Made-up data."""
import json
import zipfile
from datetime import datetime

import pytest
from sqlalchemy import func, text

from app import dedup, processing
from app.database import Base, SessionLocal, engine, new_batch_upload
from app.importers import utils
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


def import_zip(db, files):
    batch = ImportBatch(original_filename="export.zip", status=ImportStatus.pending)
    db.add(batch)
    db.commit()
    upload = new_batch_upload(batch.id)
    with zipfile.ZipFile(upload, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content if isinstance(content, str) else json.dumps(content))
    processing.process_import(batch.id, [upload])
    db.expire_all()
    batch = db.get(ImportBatch, batch.id)
    assert batch.status == ImportStatus.done, batch.error_message
    return batch.id


def csv_file(header, *rows):
    return "\n".join([header, *rows]) + "\n"


def messenger(title, sender):
    return {f"your_instagram_activity/messages/inbox/t/message_1.json": {"title": title, "messages": [
        {"sender_name": sender, "timestamp_ms": 1735732800123, "content": "hello"},
        {"sender_name": "Jane Doe", "timestamp_ms": 1735732860456, "content": "hi"},
    ]}}


def reddit(ip):
    return {
        "comments.csv": csv_file("id,permalink,date,ip,subreddit,gildings,link,parent,body",
                                 f"c1,,2025-01-02 10:00:00 UTC,{ip},example,0,,,Nice"),
        "posts.csv": csv_file("id,permalink,date,ip,subreddit,gildings,title,url,body",
                              f"p1,,2025-01-02 11:00:00 UTC,{ip},example,0,Title,,Text"),
        "messages_archive.csv": csv_file("id,permalink,thread_id,date,ip,from,to,subject,body",
                                         f"m1,,,2025-01-02 12:00:00 UTC,{ip},jane,sam,Subject,Text"),
    }


def discord(minutes, played):
    return {
        "Account/user.json": {"id": "1", "username": "jane", "user_activity_application_statistics": [
            {"application_id": "42", "total_duration": minutes * 60, "last_played_at": played}]},
        "Messages/index.json": {},
    }


def uber(tip, *later):
    header = ("city_name,currency_code,product_type_name,request_timestamp_utc,begintrip_timestamp_local,status,"
              "is_completed,original_fare_local,original_fare_usd,tip_amount_local_currency")
    return {"Uber Data/Rider/rider_lifetime_trips-0.csv": csv_file(
        header,
        "Exampleville,EUR,UberX,2025-01-01 09:00:00 +0000 UTC,2025-01-01 10:10:00,completed,true,10.00,11.00,",
        f"Otherville,GBP,UberX,2025-03-01 09:00:00 +0000 UTC,2025-03-01 09:10:00,completed,true,10.00,12.50,{tip}",
        *later)}


UBER_LATER = "Exampleville,EUR,UberX,2025-03-02 09:00:00 +0000 UTC,2025-03-02 10:10:00,completed,true,10.00,12.00,"


def vinted(status, seller):
    return {
        "index.html": "<title>Vinted</title>",
        "orders/index.html": (
            "<html><head><meta charset='utf-8'></head><body><div class='cell'>"
            "<span itemprop='order_purchased'>2025-01-02 10:00:00 +0100</span>"
            f"<span itemprop='status'>{status}</span><span itemprop='last_updated'>{status}</span>"
            f"<span itemprop='seller'>{seller}</span><span itemprop='buyer'>Aucune donnée</span>"
            "<span itemprop='order_value'>4.5 EUR</span><span itemprop='wallet_amount'>0.0 EUR</span>"
            "<div itemprop='items'><div itemscope><span itemprop='item_title'>Scarf</span>"
            "<span itemprop='item_price'>4.5 EUR</span></div></div></div></body></html>"),
    }


def amazon(balance, last_order, credit):
    return {
        "Your Gift Cards & Balances/Gift Cards.csv": csv_file(
            "Currency Code,Issuance Date,Original Gift Card Balance,Remaining Gift Card Balance,Status",
            f"EUR,2025-01-02T10:00:00Z,50.00,{balance},Redeemed"),
        "Your Saved Addresses/Addresses.csv": csv_file(
            "Address Line 1,Creation Date,Municipality,Postal Code,Last Order Date,Is Address Active",
            f"1 Example Street,2020-01-02T10:00:00Z,Springfield,12345,{last_order},Yes"),
        "Your Audible Account & Membership/Credits History.csv": csv_file(
            "Plan,Issue Date,Expire Date,Original Credit,Consumed Credit,Consumed Date,Consumed Status,Credit Status",
            f"Monthly,2025-01-02T00:00:00Z,2026-01-02T00:00:00Z,1.00,{credit}"),
        "Retail.OrderHistory.1.csv": "Order ID,Product Name\n",
    }


def kindle(named):
    files = {"Kindle.Devices.ReadingSession.csv": csv_file(
        "start_timestamp,end_timestamp,ASIN,total_reading_millis,device_serial_number",
        "2025-01-02T20:00:00Z,2025-01-02T20:30:00Z,B000000001,1800000,G000TEST0001")}
    if named:
        files["Digital Content Orders.csv"] = csv_file("ASIN,Product Name", "B000000001,An Example Book")
    return files


def youtube(in_library):
    activity = [{"header": "YouTube Music", "title": "Vous avez regardé A Song",
                 "titleUrl": "https://music.youtube.com/watch?v=abcdefghijk",
                 "subtitles": [{"name": "Some Artist - Topic"}], "time": "2025-01-02T10:00:00Z"}]
    folder = "Takeout/YouTube et YouTube Music"
    files = {
        "Takeout/Mon activité/YouTube/Mon activité.json": activity,
        f"{folder}/playlists/Vidéos de Example.csv": csv_file(
            "ID vidéo,Code temporel de création de la vidéo de la playlist", "zyxwvutsrqp,2025-01-03T10:00:00+00:00"),
    }
    if in_library:
        files[f"{folder}/music (library and uploads)/music library songs.csv"] = csv_file(
            "ID vidéo,Song Title,Album Title,Artist Name 1",
            "abcdefghijk,A Song,An Album,Some Artist", "zyxwvutsrqp,B Song,B Album,Other Artist")
    return files


def booking(with_trip):
    report = {"RESERVATION_SERVICE": {"data": [{
        "Hotel name": "Example Hotel", "Checkin date": "2025-01-02", "Checkout date": "2025-01-04",
        "Number of nights": 2, "Reservation state": "successful"}]}}
    if with_trip:
        report["TRIPS_POWERHOUSE"] = {"topic": "Trips", "data": [{"reservations": [{
            "start": "2025-01-02", "hotel": {"name": "Example Hotel", "location": {"cc1": "it", "city": "Example"}}}]}]}
    return {"report.json": report}


def seazon(state, meals):
    order = {"order_id": "o1", "state": state, "charge_date": "2025-01-02T10:00:00Z", "prices": {"value": 40},
             "meals": [{"meal": {"name": name}, "count": 1} for name in meals]}
    return {"seazon_order.json": [order]}


@pytest.mark.parametrize("source, item_types, first, second", [
    # The thread is named after its members: one of them changes their name.
    ("instagram", {"message": 2}, messenger("Sam", "Sam"), messenger("Sam Renamed", "Sam Renamed")),
    # Reddit only gives the IP address of what was written lately.
    ("reddit", {"comment": 1, "post": 1, "message": 1}, reddit("192.0.2.1"), reddit("")),
    ("discord", {"discord_game": 1}, discord(60, "2025-01-02T10:00:00+00:00"), discord(90, "2025-02-02T10:00:00+00:00")),
    # A tip given after the first export.
    ("uber", {"uber_trip": 2}, uber(""), uber("2.00")),
    # A later ride brings a closer exchange rate for the ride abroad.
    ("uber", {"uber_trip": 3}, uber(""), uber("", UBER_LATER)),
    ("vinted", {"vinted_purchase": 0, "vinted_cancelled_order": 1},
     vinted("En attente", "Aucune donnée"), vinted("Commande annulée", "Aucune donnée")),
    ("vinted", {"vinted_purchase": 1}, vinted("Terminée", "sam"), vinted("Terminée", "Aucune donnée")),
    ("amazon", {"gift_card": 1, "saved_address": 1, "audible_credit": 1},
     amazon("50.00", "2025-01-05T10:00:00Z", "0.00,,,Available"),
     amazon("12.00", "2025-06-05T10:00:00Z", "1.00,2025-03-01T00:00:00Z,Used,Used")),
    # The Kindle files alone, then with the orders that name the book.
    ("amazon", {"reading_session": 1}, kindle(False), kindle(True)),
    ("google", {"music_played": 1, "playlist_entry": 1}, youtube(False), youtube(True)),
    ("booking", {"booking_stay": 1}, booking(False), booking(True)),
    ("seazon", {"seazon_order": 1, "meal": 2}, seazon("paid", ["A", "B"]), seazon("shipped", ["A", "C"])),
])
def test_a_record_in_two_exports_is_counted_once(db, source, item_types, first, second):
    db.execute(text("DELETE FROM items WHERE source = :source"), {"source": source})
    db.commit()
    import_zip(db, first)
    latest = import_zip(db, second)
    for item_type, expected in item_types.items():
        kept = db.query(Item).filter(Item.source == source, Item.item_type == item_type,
                                     Item.is_duplicate.is_(False)).all()
        assert (item_type, len(kept)) == (item_type, expected)
        assert {item.batch_id for item in kept} <= {latest}


def test_identical_messages_of_two_threads_both_count(db):
    """The thread is no longer part of what identifies a message: the same
    text sent to two people in the same second is still two messages."""
    db.execute(text("DELETE FROM items WHERE source = 'instagram'"))
    db.commit()
    files = {f"your_instagram_activity/messages/inbox/{name}/message_1.json": {"title": name, "messages": [
        {"sender_name": "Jane Doe", "timestamp_ms": 1735732800123, "content": "Happy new year"}]}
        for name in ("Sam", "Alex")}
    for _ in range(2):
        import_zip(db, files)
        kept = db.query(Item).filter(Item.source == "instagram", Item.is_duplicate.is_(False)).all()
        assert sorted(item.context for item in kept) == ["Alex", "Sam"]


def test_another_passage_of_the_same_book_is_another_highlight(db):
    """The book's name is left out of what identifies a highlight, not the
    passage: one deleted and one added between two exports are two."""
    for passage in ("First passage", "Second passage"):
        import_zip(db, {**kindle(True), "whispersync.csv": csv_file(
            "ASIN,Annotation Type,Highlight,Is Deleted", f"B000000001,kindle.highlight,{passage},No")})
    kept = db.query(Item).filter(Item.item_type == "kindle_highlight", Item.is_duplicate.is_(False)).all()
    assert sorted(item.content for item in kept) == ["First passage", "Second passage"]


def test_fingerprints_of_an_older_version_are_recomputed_at_startup(db, monkeypatch):
    """What identifies a record changes with a version: the stored items get
    the new fingerprint, or the next export would match none of them."""
    db.execute(text("DELETE FROM items WHERE source = 'reddit'"))
    db.commit()
    import_zip(db, reddit("192.0.2.1"))
    second = import_zip(db, reddit(""))
    db.execute(text("UPDATE items SET fingerprint = 'old-' || id, is_duplicate = 0 WHERE source = 'reddit'"))
    db.commit()

    def kept():
        db.expire_all()
        rows = db.query(Item).filter(Item.source == "reddit", Item.is_duplicate.is_(False)).all()
        return sorted((item.batch_id, item.item_type) for item in rows)

    assert len(kept()) == 6
    dedup.backfill(db)
    assert kept() == [(second, "comment"), (second, "message"), (second, "post")]

    # Done once: nothing is left to do at the next start.
    redone = []
    monkeypatch.setattr(dedup, "assign_fingerprints", lambda _db, batch_id: redone.append(batch_id))
    dedup.backfill(db)
    assert redone == []


# ────────────────────────────────────────────────
# A playlist filled in one go, a photo without an extension
# ────────────────────────────────────────────────

def kept_items(db, source, item_type):
    db.expire_all()
    return db.query(Item).filter(Item.source == source, Item.item_type == item_type, Item.is_duplicate.is_(False)).all()


def wipe(db, source):
    db.execute(text("DELETE FROM items WHERE source = :source"), {"source": source})
    db.commit()


def outdate(db, source):
    db.execute(text("UPDATE items SET fingerprint = 'old-' || id, is_duplicate = 0 WHERE source = :source"),
               {"source": source})
    db.commit()


def playlist(*ids, stamp="2025-01-03T10:00:00+00:00"):
    return {"Takeout/YouTube et YouTube Music/playlists/Vidéos de Example.csv": csv_file(
        "ID vidéo,Code temporel de création de la vidéo de la playlist", *[f"{i},{stamp}" for i in ids])}


@pytest.mark.parametrize("stamp, first, second, expected", [
    ("2025-01-03T10:00:00+00:00", "abc", "bc", "abc"),   # saved in one go, one removed since
    ("", "a", "b", "ab"),                                # no date at all
])
def test_the_videos_of_a_playlist_are_told_apart(db, stamp, first, second, expected):
    wipe(db, "google")
    for names in (first, second):
        import_zip(db, playlist(*[name * 11 for name in names], stamp=stamp))
    assert sorted(i.title for i in kept_items(db, "google", "playlist_entry")) == [name * 11 for name in expected]


def test_a_photo_without_an_extension_is_imported(db):
    wipe(db, "google")
    import_zip(db, {**playlist("bbbbbbbbbbb"), "Takeout/Google Photos/Album/2012-05-01.supplemental-metadata.json": {
        "title": "2012-05-01", "photoTakenTime": {"timestamp": "1335830400"}, "url": "https://photos.google.com/x"}})
    assert len(kept_items(db, "google", "photo")) == 1


# ────────────────────────────────────────────────
# The recompute at startup, cut short
# ────────────────────────────────────────────────

def test_a_stop_before_the_copies_are_elected_is_made_up_for_at_the_next_start(db, monkeypatch):
    wipe(db, "reddit")
    import_zip(db, reddit("192.0.2.1"))
    import_zip(db, reddit(""))
    outdate(db, "reddit")

    def stop(*_args):
        raise SystemExit
    with monkeypatch.context() as patch:
        patch.setattr(dedup, "refresh_duplicates", stop)
        with pytest.raises(SystemExit):
            dedup.backfill(db)
    db.rollback()
    dedup.backfill(db)
    assert len(kept_items(db, "reddit", "comment")) == 1


def test_a_stop_before_identical_records_are_told_apart_is_made_up_for(db, monkeypatch):
    wipe(db, "instagram")
    import_zip(db, {f"your_instagram_activity/messages/inbox/{name}/message_1.json": {"title": name, "messages": [
        {"sender_name": "Jane Doe", "timestamp_ms": 1735732800123, "content": "Happy new year"}]}
        for name in ("Sam", "Alex")})
    assert len(kept_items(db, "instagram", "message")) == 2
    outdate(db, "instagram")
    execute = db.execute

    def stop(statement, *args, **kwargs):
        if "ROW_NUMBER" in str(statement):
            raise SystemExit
        return execute(statement, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(db, "execute", stop)
        with pytest.raises(SystemExit):
            dedup.backfill(db)
    db.rollback()
    dedup.backfill(db)
    dedup.refresh_duplicates(db, "instagram")
    assert sorted(i.context for i in kept_items(db, "instagram", "message")) == ["Alex", "Sam"]


def test_an_import_deleted_during_the_recompute_does_not_end_it(db, monkeypatch):
    wipe(db, "reddit")
    gone = import_zip(db, reddit("192.0.2.1"))
    import_zip(db, reddit(""))
    outdate(db, "reddit")
    signature, deleted = dedup.item_signature, []

    def delete_then_sign(*args):
        if not deleted:
            deleted.append(gone)
            with SessionLocal() as other:
                other.execute(text("DELETE FROM items WHERE batch_id = :batch"), {"batch": gone})
                other.commit()
        return signature(*args)
    monkeypatch.setattr(dedup, "item_signature", delete_then_sign)
    dedup.backfill(db)
    assert len(kept_items(db, "reddit", "comment")) == 1


def test_a_line_with_more_values_than_columns_is_logged(tmp_path, caplog):
    path = tmp_path / "orders.csv"
    path.write_text("name,amount\nCable, 2 m,3\nLamp,4\nSeparators,5,,\n")
    assert [row["name"] for row in utils.csv_dict_rows(path)] == ["Cable", "Lamp", "Separators"]
    assert "orders.csv: 1 line(s) with more values than columns" in caplog.text
