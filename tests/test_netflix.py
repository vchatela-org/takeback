import io
import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import anonymize, dedup, importers, influx_export, platforms, stats  # noqa: E402
from app.importers import netflix  # noqa: E402

# A made-up export in the shape of a real one: a folder per theme, CSVs with a
# header row, two profiles sharing the account. Every title, name and device
# below is invented.
FILES = {
    "CONTENT_INTERACTION/ViewingActivity.csv": "\n".join([
        "Profile Name,Start Time,Duration,Attributes,Title,Supplemental Video Type,Device Type,Bookmark,"
        "Latest Bookmark,Country",
        # Two episodes of one show, a film whose name holds colons, a trailer.
        "Alex,2026-03-01 20:00:00,00:45:00,,Show A: Saison 1: Le début (Épisode 1),,Smart TV X,00:45:00,"
        "Not latest view,FR (France)",
        'Alex,2026-03-02 21:00:00,0:50:00,"Autoplayed: user action: None; ",Show A: Saison 1: La suite (Épisode 2),,'
        "Smart TV X,00:50:00,00:50:00,FR (France)",
        "Sam,2026-03-02 22:00:00,01:40:00,,Mission: Impossible: Film B,,Phone Y,01:40:00,01:40:00,FR (France)",
        "Sam,2026-03-03 18:00:00,00:01:30,,Show C: Saison 2,TRAILER,Phone Y,00:01:30,00:01:30,FR (France)",
        # No title: nothing to show.
        "Sam,2026-03-04 18:00:00,00:10:00,,,,Phone Y,00:10:00,00:10:00,FR (France)",
    ]),
    "CONTENT_INTERACTION/SearchHistory.csv": "\n".join([
        "Profile Name,Device,Is Kids,Query Typed,Displayed Name,Action,Section,Utc Timestamp,Country Iso Code",
        "Sam,Phone Y,0,show a,Show A,play,search,2026-03-01 19:55:00,FR",
    ]),
    "CONTENT_INTERACTION/MyList.csv": "\n".join([
        "Profile Name,Title Name,Country,Utc Title Add Date",
        "Alex,Film D,FR (France),2026-02-10",
    ]),
    "CONTENT_INTERACTION/Ratings.csv": "\n".join([
        "Profile Name,Title Name,Rating Type,Star Value,Thumbs Value,Device Model,Event Utc Ts,Region View Date",
        "Alex,Show A,thumb,,3,Smart TV X,2026-03-05 10:00:00,",
    ]),
    "CONTENT_INTERACTION/IndicatedPreferences.csv": "\n".join([
        "Profile Name,Show,Has Watched,Is Interested,Event Date",
        "Sam,Show C,false,true,2026-01-01",
    ]),
    "PAYMENT_AND_BILLING/BillingHistory.csv": "\n".join([
        "Transaction Date,Service Period Start Date,Service Period End Date,Description,Payment Type,Mop Last 4,"
        "Mop Creation Date,Mop Pmt Processor Desc,Item Price Amt,Currency,Tax Amt,Gross Sale Amt,Pmt Txn Type,"
        "Pmt Status,Final Invoice Result,Country,Next Billing Date",
        # Two monthly charges, a declined one, and a card check with no period.
        "2026-01-23,2026-01-23,2026-02-22,Standard,CC,0000,2025-01-01,PROC,11.24,EUR,2.25,13.49,SALE,APPROVED,"
        "SETTLED,FR,2026-02-23",
        "2026-02-23,2026-02-23,2026-03-22,Standard,CC,0000,2025-01-01,PROC,11.24,EUR,2.25,13.49,SALE,APPROVED,"
        "SETTLED,FR,2026-03-23",
        "2026-03-23,2026-03-23,2026-04-22,Standard,CC,0000,2025-01-01,PROC,11.24,EUR,2.25,13.49,SALE,DECLINED,"
        ",FR,2026-03-24",
        "2025-01-01,,,Vérification,CC,0000,2025-01-01,PROC,,EUR,,0.00,VERIFY,APPROVED,,FR,",
        # A charge as recent exports write it: the payment method's row, then the
        # subscription row as NEW and as APPROVED -- one payment, tax included.
        "2026-04-23,,,payment_transaction,PAYPAL,B-0000TEST,2025-01-01,,,EUR,,9.99,SALE,NEW,,FR,",
        "2026-04-23,2026-04-23,2026-05-22,SUBSCRIPTION,PAYPAL,,2025-01-01,PAYPAL,9.99,EUR,1.67,9.99,SALE,NEW,"
        "SETTLED,FR,2026-05-23",
        "2026-04-23,,,payment_transaction,PAYPAL,B-0000TEST,2025-01-01,,,EUR,,9.99,SALE,APPROVED,,FR,",
        "2026-04-23,2026-04-23,2026-05-22,SUBSCRIPTION,PAYPAL,,2025-01-01,PAYPAL,9.99,EUR,1.67,9.99,SALE,"
        "APPROVED,SETTLED,FR,2026-05-23",
    ]),
    "ACCOUNT/SubscriptionHistory.csv": "\n".join([
        "Subscription Opened Ts,Subscription Closed Ts,Is Customer Initiated Cancel,Is Free Trial At Signup,"
        "Signup Plan Category,Signup Max Concurrent Streams,Signup Max Streaming Quality,Plan Change Date,"
        "Plan Change Old Category,Plan Change New Category,Plan Change Old Max Concurrent Streams,"
        "Plan Change New Max Concurrent Streams,Plan Change Old Max Streaming Quality,"
        "Plan Change New Max Streaming Quality",
        "2025-01-01 10:00:00,,0,0,Essentiel,1,HD,,,,,,,",
        "2025-01-01 10:00:00,,0,0,Essentiel,1,HD,20250601,Essentiel,Standard,1,2,HD,FHD",
    ]),
    "DEVICES/Devices.csv": "\n".join([
        "Profile Name,Esn,Profile First Playback Date For User Generated Plays,Deactivation Time,"
        "Acct Last Playback Date For User Generated Plays,Acct Last Playback Date,"
        "Profile Last Playback Date For User Generated Plays,Acct First Playback Date For User Generated Plays,"
        "Profile First Playback Date,Profile Last Playback Date,Device Type,Acct First Playback Date",
        "Alex,ESN-0000,,,,2026-03-02 21:00:00,,,2025-01-02 20:00:00,2026-03-02 21:00:00,Smart TV X,",
    ]),
    "PROFILES/Profiles.csv": "\n".join([
        "Profile Name,Email Address,Game Handle,Profile Creation Time,Maturity Level,Gender,Date Of Birth,"
        "Primary Lang,Has Auto Playback,Max Stream Quality,Profile Lock Enabled",
        "Alex,someone@example.invalid,,2025-01-01 10:05:00,Adulte,,19900101,fr,1,FHD,0",
    ]),
    # Read by no one: their presence must not matter.
    "ACCOUNT/TermsOfUse.csv": "Tou Accepted Date\n2025-01-01T10:00:00\n",
    "CLICKSTREAM/Clickstream.csv": "Navigation Level,Profile Name,Webpage Url,Source,Click Utc Ts,Referrer Url\n",
}


def write_export(root: Path) -> Path:
    for name, content in FILES.items():
        path = root / "EXPORT" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content + "\n", encoding="utf-8")
    return root


@pytest.fixture()
def export(tmp_path):
    return write_export(tmp_path)


@pytest.fixture()
def items(export):
    return list(netflix.NetflixImporter().parse(export))


def by_type(items, item_type):
    return [item for item in items if item.item_type == item_type]


def test_detected_as_netflix(export, tmp_path_factory):
    assert importers.detect(export).key == "netflix"
    other = tmp_path_factory.mktemp("not-netflix")
    (other / "ViewingActivity.csv").write_text("Title\nx\n")  # no theme folder: not enough
    assert not netflix.NetflixImporter().detect(other)


def test_views_split_episodes_from_films_and_trailers(items):
    views = by_type(items, "netflix_view")
    assert [(v.content, (v.fields or {}).get("Épisode")) for v in views] == [
        ("Show A", "Le début (Épisode 1)"),
        ("Show A", "La suite (Épisode 2)"),
        ("Mission: Impossible: Film B", None),  # colons, but no season: a film
    ]
    first = views[0]
    assert first.timestamp == datetime(2026, 3, 1, 20, 0)
    assert first.context == "Alex" and first.fields["Profil"] == "Alex"
    assert first.fields["Durée vue"] == "45 min" and first.fields["Appareil"] == "Smart TV X"
    assert first.fields["Série"] == "Show A" and first.fields["Saison"] == "Saison 1"
    assert views[1].fields["Lecture automatique"] == "Oui" and "Lecture automatique" not in first.fields
    assert views[2].fields["Durée vue"] == "100 min"

    (trailer,) = by_type(items, "netflix_preview")
    assert trailer.content == "Show C" and trailer.fields["Type"] == "Bande-annonce"


def test_other_content_files(items):
    (search,) = by_type(items, "netflix_search")
    assert search.title == "show a" and search.fields["Titre proposé"] == "Show A"
    assert search.fields["Profil enfant"] == "Non"
    (listed,) = by_type(items, "netflix_list_item")
    assert listed.title == "Film D" and listed.timestamp == datetime(2026, 2, 10)
    (rating,) = by_type(items, "netflix_rating")
    assert rating.fields["Avis"] == "J'adore"
    (pref,) = by_type(items, "netflix_preference")
    assert pref.fields == {"Profil": "Sam", "Intéressé": "Oui", "Déjà vu": "Non"}


def test_only_billed_periods_are_payments(items):
    payments = by_type(items, "netflix_payment")
    assert [p.timestamp.month for p in payments] == [1, 2, 4]
    assert payments[0].fields["Montant"] == "13.49 EUR" and payments[0].fields["Offre"] == "Standard"
    assert payments[0].fields["Prix hors taxes"] == "11.24 EUR"
    assert payments[0].fields["Période"] == "du 23/01/2026 au 22/02/2026"
    assert "0000" not in json.dumps(payments[0].fields)  # the card's last digits stay out
    april = payments[2]  # four rows, one payment: the APPROVED subscription row
    assert april.fields["Statut"] == "Accepté / Réglé" and april.fields["Offre"] == "Abonnement"
    assert april.fields["Prix hors taxes"] == "8.32 EUR" and april.fields["Montant"] == "9.99 EUR"
    others = by_type(items, "netflix_billing_event")
    assert len(others) == 5  # declined, the card check, and April's three other rows
    assert not any("B-0000TEST" in json.dumps(e.raw) for e in others)  # PayPal's agreement id stays out


def test_subscription_device_and_profile(items):
    subs = by_type(items, "netflix_subscription")
    assert [s.title for s in subs] == ["Abonnement : Essentiel", "Changement d'offre : Essentiel → Standard"]
    assert subs[1].timestamp == datetime(2025, 6, 1)
    (device,) = by_type(items, "netflix_device")
    assert device.title == "Smart TV X" and device.fields["Premier visionnage"] == "02/01/2025"
    assert "ESN" not in json.dumps(device.fields)
    (profile,) = by_type(items, "netflix_profile")
    assert profile.title == "Alex" and profile.fields["Lecture automatique"] == "Oui"
    assert "someone@example.invalid" not in json.dumps(profile.raw) and "19900101" not in json.dumps(profile.raw)


def test_parsers_treat_unreadable_values_as_absent():
    assert netflix.parse_clock("Calme.") is None and netflix.parse_clock("1:02:03") == 3723
    assert netflix.parse_date("20250601") == datetime(2025, 6, 1)
    assert netflix.parse_date("2025-10-27T11:14:59") == datetime(2025, 10, 27, 11, 14, 59)
    assert netflix.parse_date("-13349399") is None and netflix.parse_date("Vaste.") is None
    assert netflix.split_title("Show: Mini-série: Épisode 3") == ("Show", "Mini-série", "Épisode 3")
    assert netflix.split_title("Star Wars: Episode IV: A New Hope")[0] == "Star Wars: Episode IV: A New Hope"


def test_latest_bookmark_is_not_part_of_a_views_identity(items):
    view = by_type(items, "netflix_view")[1]
    args = ("netflix", view.item_type, view.category, view.timestamp, view.title, view.content, view.author,
            view.context)
    before = dedup.item_signature(*args, json.dumps(view.fields))
    later = dict(view.fields, **{"Dernière position": "Not latest view"})
    assert dedup.item_signature(*args, json.dumps(later)) == before


def test_video_and_purchase_wiring():
    assert "netflix_view" in stats.VIDEO_ITEM_TYPES
    keys = [v.key for v in platforms.available_views(["netflix_view", "netflix_payment"])]
    assert "video" in keys and "purchases" in keys
    assert platforms.get("netflix").label == "Netflix" and platforms.is_supported("netflix")
    assert stats.purchase_category("netflix_payment", {"Offre": "Standard"}) == "Standard"
    assert stats.purchase_group_dimensions("netflix")["category"] == "Offre"
    assert stats.purchase_line_type("netflix") == "netflix_payment"
    assert influx_export._KIND_BY_PURCHASE["netflix_payment"] == "subscription"


def _rows(items):
    return [(i, item.timestamp, item.item_type, item.context, item.content, json.dumps(item.fields))
            for i, item in enumerate(items)]


def test_video_dashboard_names_the_service_and_ranks_profiles(items):
    rows = _rows(by_type(items, "netflix_view"))
    axis = stats.build_video_dashboard(rows, "month")
    assert axis["minutes_series"][0]["label"] == "Netflix"
    assert axis["total_minutes"] == 195.0
    assert [(p["label"], p["minutes"], p["views"]) for p in stats.build_video_profiles(rows)] == [
        ("Sam", 100.0, 1), ("Alex", 95.0, 2),
    ]
    assert [t["label"] for t in stats.build_video_titles(rows)] == ["Mission: Impossible: Film B", "Show A"]


def test_anonymized_copy_keeps_its_shape_and_imports_the_same(export, tmp_path_factory, monkeypatch):
    # Faker's fr_FR first-name pool contains "Alex", one of the fixture's real
    # profile names: a random draw can put it in the anonymized copy and make
    # the "real names are gone" check below fail at random. A deterministic
    # pool (rather than a seed) keeps the test stable across faker upgrades.
    from faker import Faker as FakerBase

    class DeterministicFaker(FakerBase):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._profile_no = 0

        def first_name(self):
            self._profile_no += 1
            return f"Profil{self._profile_no}"

    monkeypatch.setattr(anonymize, "Faker", DeterministicFaker)
    tmp_path = tmp_path_factory.mktemp("netflix-anon")  # outside the export it reads
    dest = tmp_path / "anon.zip"
    assert anonymize.anonymize_export(export, dest, source_key="netflix") == []
    with zipfile.ZipFile(dest) as zf:
        texts = {name: zf.read(name).decode("utf-8") for name in zf.namelist()}
        out = tmp_path / "anon"
        zf.extractall(out)
    everything = "\n".join(texts.values())
    for real in ("Alex", "Sam", "Show A", "Smart TV X", "someone@example.invalid", "Le début"):
        assert real not in everything
    assert "TRAILER" in everything and "Saison 1" in everything  # Netflix's vocabulary, kept

    again = list(netflix.NetflixImporter().parse(out))
    original = list(netflix.NetflixImporter().parse(export))
    assert Counter(i.item_type for i in again) == Counter(i.item_type for i in original)
    views = by_type(again, "netflix_view")
    assert all(v.timestamp and v.fields.get("Durée vue") for v in views)  # dates and durations survive
    assert views[0].content == views[1].content and views[0].context == views[1].context  # consistent fakes
    assert by_type(again, "netflix_subscription")[1].timestamp is not None  # "20250601" stays a date


def test_a_nonzero_amount_never_anonymizes_to_zero(monkeypatch):
    # A tiny random draw used to be written as "0.00", which the importer
    # reads as "nothing charged" (_billed_period skips a gross of zero). For
    # a billing charge written on several rows that made the anonymized copy
    # classify them at random -- the 3 payments became 1 in CI. Keep the
    # shape of the real value: nonzero stays nonzero, a real zero stays zero.
    monkeypatch.setattr(anonymize.random, "uniform", lambda low, high: 0.0001)
    anonymizer = anonymize.Anonymizer(anonymize.PathAnonymizer(anonymize.Faker("fr_FR")))
    assert anonymizer._pseudo_amount("13.49") == "0.01"
    assert anonymizer._pseudo_amount("0.00") == "0.00"


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from app import processing
    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import ImportBatch, ImportStatus

    root = write_export(tmp_path_factory.mktemp("netflix-export"))
    Base.metadata.create_all(engine)
    db = SessionLocal()
    batch = ImportBatch(original_filename="netflix.zip", status=ImportStatus.parsing)
    db.add(batch)
    db.commit()
    processing._detect_and_parse(db, batch, root)
    db.close()
    with TestClient(app) as c:
        yield c


def test_pages_render(client):
    for path in ("/p/netflix", "/p/netflix/video", "/p/netflix/purchases", "/p/netflix/activity",
                 "/browse?source=netflix"):
        response = client.get(path)
        assert response.status_code == 200, path
    page = client.get("/p/netflix/video").text
    assert "Profils" in page and "Visionnages Netflix" not in page  # JS builds the title, not the HTML
    assert "Prime Video" not in page
    panel = client.get("/p/netflix/panel", params={"item_type": "netflix_view", "context": "Sam"}).text
    assert "Mission: Impossible: Film B" in panel and "Show A" not in panel
