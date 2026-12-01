import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import anonymize, importers, influx_export, platforms, stats  # noqa: E402
from app.importers import uber  # noqa: E402

TRIP_HEADER = (
    "city_name,currency_code,product_type_name,request_timestamp_local,request_timestamp_utc,"
    "begintrip_timestamp_local,dropoff_timestamp_local,begintrip_string,destination_string,"
    "trip_distance_miles,trip_duration_seconds,request_to_begin_duration_seconds,status,is_completed,"
    "original_fare_local,client_upfront_fare_local,tip_amount_local_currency,cancellation_fee_local,"
    "surge_multiplier,is_surged,payment_type,card_number,is_airport_trip,original_fare_usd,tip_currency_code"
)

# A made-up export in the shape of a real one: an "Uber Data" folder, CSVs with
# a header row, a split file's "-0" suffix. Every place, restaurant and dish
# below is invented.
FILES = {
    "Uber Data/Rider/rider_lifetime_trips-0.csv": "\n".join([
        TRIP_HEADER,
        # Two rides taken in one city, one with a tip and a surge.
        "Ville A,EUR,UberX,2026-03-01 20:00:00,2026-03-01 19:00:00 +0000 UTC,2026-03-01 20:05:00,"
        "2026-03-01 20:25:00,1 rue Un,2 rue Deux,6.2137,1200,300,COMPLETED,true,15.50,15.00,2.00,,"
        "1.5,true,card,1234,false,17.2222,EUR",
        "Ville A,EUR,Green,2026-03-08 08:00:00,2026-03-08 07:00:00 +0000 UTC,2026-03-08 08:10:00,"
        "2026-03-08 08:30:00,2 rue Deux,Gare Centrale,3.10686,,,COMPLETED,true,9.00,,,,,,card,1234,false,10.00,",
        # A ride abroad, written without is_completed: its status says it. Priced
        # in pounds, 0.8 to the dollar; the nearest euro ride says 0.9.
        "Ville B,GBP,uberX,2026-04-02 10:00:00,2026-04-02 09:00:00 +0000 UTC,2026-04-02 10:02:00,"
        "2026-04-02 10:30:00,Hotel,Airport,10,1680,,COMPLETED,,30.00,,,,,,card,,true,37.50,",
        # An older ride: no fare and no currency, only a tip in its own currency.
        "Ville C,,UberX,2018-05-01 10:00:00,2018-05-01 14:00:00 +0000 UTC,2018-05-01 10:05:00,"
        "2018-05-01 10:20:00,Ici,Là,2,900,,COMPLETED,true,,,3.00,,,,card,,false,,CAD",
        # Cancelled by the rider, for a fee; cancelled without one.
        "Ville A,EUR,UberX,2026-03-10 12:00:00,2026-03-10 11:00:00 +0000 UTC,,,,3 rue Trois,,,,"
        "RIDER_CANCELED,false,,,,5.00,,,card,,false,,",
        "Ville A,EUR,UberX,2026-03-11 12:00:00,2026-03-11 11:00:00 +0000 UTC,,,,3 rue Trois,,,,"
        "UNFULFILLED,false,,,,,,,,,false,,",
        # No date at all: nothing to place.
        "Ville A,EUR,UberX,,,,,,,,,,COMPLETED,true,1.00,,,,,,,,,,",
    ]),
    "Uber Data/Eats/eats_order_details-0.csv": "\n".join([
        "City_Name,Restaurant_Name,Request_Time_Local,Final_Delivery_Time_Local,Order_Status,Item_Name,"
        "Item_quantity,Customizations,Customization_Cost_Local,Special_Instructions,Item_Price,Order_Price,"
        "Currency,Order_UUID,Device_Type,Create_Timestamp,Fulfillment_Type,Customization_Details",
        # One order of two articles: the total (fees included) is written on both rows.
        "Ville A,Pizzeria Test,2026-03-05 19:30:00,2026-03-05 20:05:00,completed,Pizza Une,2,,,,"
        "20.00,27.90,EUR,order-1,iphone,2026-03-05 18:30:00,DELIVERY,Sans olives",
        "Ville A,Pizzeria Test,2026-03-05 19:30:00,2026-03-05 20:05:00,completed,Boisson,1,,,,"
        "3.00,27.90,EUR,order-1,iphone,2026-03-05 18:30:00,DELIVERY,",
        # A cancelled order.
        "Ville A,Sushi Test,2026-03-06 12:00:00,,canceled,Plateau,1,,,,15.00,17.50,EUR,order-2,iphone,"
        "2026-03-06 11:00:00,PICKUP,",
    ]),
    "Uber Data/Account and Profile/customer_support_tickets-0.csv": "\n".join([
        "Creator,Message,Date",
        "Rider,Mon chauffeur a pris un détour.,2026-03-02T10:00:00",
    ]),
    # Read by no one: the app's own event log, and the account's identity.
    "Uber Data/Rider/rider_app_analytics-0.csv": "\n".join([
        "Event_Time_UTC,msg.location.lat,msg.location.lng,msg.rider_app.device.ip_address",
        "2026-03-01 19:00:00 +0000 UTC,48.1,2.3,192.0.2.1",
    ]),
    "Uber Data/Account and Profile/rider_account_profile_information-0.csv": "\n".join([
        "firstname,lastname,email",
        "Prénom,Nom,someone@example.invalid",
    ]),
}


def write_export(root: Path) -> Path:
    for rel, content in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content + "\n", encoding="utf-8")
    return root


@pytest.fixture()
def export(tmp_path):
    return write_export(tmp_path)


@pytest.fixture()
def items(export):
    return list(uber.UberImporter().parse(export))


def by_type(items, item_type):
    return [item for item in items if item.item_type == item_type]


def _rows(items):
    return [(i, item.timestamp, item.item_type, item.context, item.content, json.dumps(item.fields))
            for i, item in enumerate(items)]


def test_detected_as_uber(export, tmp_path_factory):
    assert importers.detect(export).key == "uber"
    other = tmp_path_factory.mktemp("not-uber")
    (other / "trips.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert not uber.UberImporter().detect(other)


def test_rides(items):
    trips = sorted(by_type(items, "uber_trip"), key=lambda t: t.timestamp)
    assert len(trips) == 4
    old, trips = trips[0], trips[1:]
    # No fare: no amount (a tip alone is not what the ride cost).
    assert "Montant" not in old.fields and old.fields["Pourboire"] == "3.00 CAD"
    first = trips[0]
    assert first.timestamp == datetime(2026, 3, 1, 20, 5)  # picked up, in the city's time
    assert first.title == "1 rue Un → 2 rue Deux" and first.content == "Ville A" and first.author == "UberX"
    assert first.fields["Montant"] == "17.50 EUR"  # fare + tip
    assert first.fields["Prix de la course"] == "15.50 EUR" and first.fields["Pourboire"] == "2.00 EUR"
    assert first.fields["Distance"] == "10.0 km" and first.fields["Durée"] == "20 min"
    assert first.fields["Majoration"] == "× 1.5" and first.fields["Statut"] == "Terminée"
    assert "card_number" not in first.raw
    # No duration in the file: worked out from pick-up and drop-off.
    assert trips[1].fields["Durée"] == "20 min" and trips[1].fields["Montant"] == "9.00 EUR"
    # Pounds -> dollars at the ride's own rate, -> euros at the nearest euro ride's.
    assert trips[2].fields["Montant"] == "33.75 EUR" and trips[2].fields["Montant d'origine"] == "30.00 GBP"
    assert trips[2].author == "UberX" and trips[2].fields["Aéroport"] == "Oui"  # "uberX", one product
    assert "Montant d'origine" not in first.fields

    (fee,) = by_type(items, "uber_cancellation_fee")
    assert fee.fields["Montant"] == "5.00 EUR" and fee.fields["Service"] == "Frais d'annulation"
    assert fee.fields["Statut"] == "Annulée par vous"
    (canceled,) = by_type(items, "uber_trip_canceled")
    assert "Montant" not in canceled.fields and canceled.fields["Statut"] == "Sans chauffeur"


def test_eats_orders(items):
    (order,) = by_type(items, "uber_eats_order")
    assert order.title == "Pizzeria Test" and order.fields["Montant"] == "27.90 EUR"  # once, not per row
    assert order.fields["Articles"] == "3" and order.fields["Mode"] == "Livraison"
    assert order.fields["Délai"] == "35 min" and order.fields["Service"] == "Uber Eats"
    lines = [i for i in by_type(items, "uber_eats_item") if i.context == order.context]
    assert [(i.title, i.fields.get("Quantité")) for i in lines] == [("Pizza Une", "2"), ("Boisson", "1")]
    assert lines[0].fields["Options"] == "Sans olives"
    (canceled,) = by_type(items, "uber_eats_canceled")
    assert "Montant" not in canceled.fields and canceled.fields["Total de la commande"] == "17.50 EUR"


def test_left_out_files(items):
    assert Counter(i.item_type for i in items) == Counter({
        "uber_trip": 4, "uber_cancellation_fee": 1, "uber_trip_canceled": 1, "uber_eats_order": 1,
        "uber_eats_canceled": 1, "uber_eats_item": 3, "uber_support_message": 1,
    })
    text = json.dumps([[i.title, i.content, i.fields, i.raw] for i in items], ensure_ascii=False)
    assert "192.0.2.1" not in text and "someone@example.invalid" not in text


def test_unknown_words_are_absent_not_guessed():
    # An anonymized copy: statuses and currencies replaced by words.
    row = {"status": "Calme.", "is_completed": "Beau.", "dropoff_timestamp_local": "2026-01-01T10:00:00"}
    assert uber.trip_happened(row)
    assert not uber.trip_happened({"status": "Calme.", "is_completed": ""})
    assert uber._currency("Bruit.") is None and uber._currency("eur") == "EUR"
    assert uber.parse_date("2016-10-26 00:40:27 +0000 UTC") == datetime(2016, 10, 26, 0, 40, 27)
    assert uber.parse_date("Calme.") is None
    assert uber.file_name(Path("eats_order_details-12.csv")) == "eats_order_details"


def test_purchase_and_rides_wiring(items):
    keys = [v.key for v in platforms.available_views(["uber_trip", "uber_eats_order"])]
    assert "rides" in keys and "purchases" in keys
    assert platforms.get("uber").label == "Uber" and platforms.is_supported("uber")
    assert stats.purchase_category("uber_trip", {"Service": "UberX"}) == "UberX"
    assert stats.purchase_category("uber_eats_order", {"Service": "Uber Eats"}) == "Uber Eats"
    dims = stats.purchase_group_dimensions("uber")
    assert dims["category"] == "Service" and "restaurant" in dims and "city" in dims
    assert "restaurant" not in stats.purchase_group_dimensions("amazon")
    assert stats.purchase_group("uber_eats_order", {"Restaurant": "Pizzeria Test"}, "restaurant") == "Pizzeria Test"
    assert influx_export._KIND_BY_PURCHASE["uber_trip"] == "ride"
    assert influx_export._KIND_BY_PURCHASE["uber_eats_order"] == "food_delivery"


def test_ride_dashboard(items):
    rows = _rows(by_type(items, "uber_trip"))
    d = stats.build_ride_dashboard(rows, "month")
    assert d["total_trips"] == 4 and d["total_km"] == 34.3 and d["total_minutes"] == 83
    assert d["currency"] == "EUR" and d["total_spend"] == 60.25  # the pounds converted
    assert d["priced_trips"] == 3  # the old ride without a fare
    assert [(e["label"], e["trips"]) for e in stats.build_ride_ranking(rows, "service")] == [
        ("UberX", 3), ("Green", 1)]
    assert [e["label"] for e in stats.build_ride_ranking(rows, "city")] == ["Ville A", "Ville B", "Ville C"]


def test_converter():
    when = datetime(2026, 1, 1)
    conv = uber.Converter([(when, "EUR", 0.9), (datetime(2026, 6, 1), "EUR", 0.8), (when, "JPY", 150.0)])
    assert conv.main == "EUR"
    assert conv.convert(10.0, "EUR", when, None) == 10.0
    assert round(conv.convert(1500.0, "JPY", datetime(2026, 5, 1), 150.0), 2) == 8.0  # nearest: June's 0.8
    assert conv.convert(1500.0, "JPY", when, None) is None  # no rate: no amount, not 1500 euros
    assert conv.convert(5.0, None, when, None) is None
    assert uber.product_name("GREEN") == "Green" and uber.product_name("uberX") == "UberX"
    assert uber.product_name("Black Van") == "Black Van"


def test_anonymized_copy_keeps_its_shape_and_imports_the_same(export, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("uber-anon")  # outside the export it reads
    dest = tmp_path / "anon.zip"
    assert anonymize.anonymize_export(export, dest, source_key="uber") == []
    with zipfile.ZipFile(dest) as zf:
        everything = "\n".join(zf.read(name).decode("utf-8") for name in zf.namelist())
        out = tmp_path / "anon"
        zf.extractall(out)
    for real in ("Pizzeria Test", "Ville A", "1 rue Un", "Gare Centrale", "Pizza Une", "order-1"):
        assert real not in everything
    for vocabulary in ("COMPLETED", "RIDER_CANCELED", "EUR", "GBP", "UberX", "DELIVERY"):
        assert vocabulary in everything  # Uber's own words, kept

    again = list(uber.UberImporter().parse(out))
    original = list(uber.UberImporter().parse(export))
    assert Counter(i.item_type for i in again) == Counter(i.item_type for i in original)
    trips = by_type(again, "uber_trip")
    assert trips[0].content == trips[1].content  # the same city, the same fake
    (order,) = by_type(again, "uber_eats_order")
    assert len([i for i in by_type(again, "uber_eats_item") if i.context == order.context]) == 2  # still grouped


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from app import processing
    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import ImportBatch, ImportStatus

    root = write_export(tmp_path_factory.mktemp("uber-export"))
    Base.metadata.create_all(engine)
    db = SessionLocal()
    batch = ImportBatch(original_filename="uber.zip", status=ImportStatus.parsing)
    db.add(batch)
    db.commit()
    processing._detect_and_parse(db, batch, root)
    db.close()
    with TestClient(app) as c:
        yield c


def test_pages_render(client):
    for path in ("/p/uber", "/p/uber/rides", "/p/uber/purchases", "/p/uber/activity", "/browse?source=uber",
                 "/p/uber/purchases?group_by=restaurant", "/p/uber/purchases?group_by=city"):
        response = client.get(path)
        assert response.status_code == 200, path
    page = client.get("/p/uber/rides").text
    assert "Par service" in page and "Ville B" in page and "Gare Centrale" in page
    panel = client.get("/p/uber/panel", params={"item_type": "uber_trip", "author": "Green"}).text
    assert "Gare Centrale" in panel and "1 rue Un" not in panel
