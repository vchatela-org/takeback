import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import anonymize, countries, dedup, importers, influx_export, platforms, stats  # noqa: E402
from app.importers import booking  # noqa: E402

EMAIL = "someone@example.invalid"


def _reservation(hotel, checkin, checkout, nights, created, state="successful", **extra):
    reservation = {
        "Stayer emails": [], "Guest name": "Jane Doe", "Booker first name": "Jane", "Booker last name": "Doe",
        "Booker email": EMAIL, "Booker address": "1 Example Street", "Booker city": "Springfield",
        "Booker zip": "12345", "Booker phone": "+15550100", "Booker IP": "192.0.2.1", "Booker country code": "fr",
        "Room reservation guest comments": "", "Hotel reservation guest comments": "",
        "Checkin date": checkin, "Checkout date": checkout, "Smoking preferences": "non-smoking",
        "Number of guests": 2, "Number of nights": nights, "Created": created, "Travel purpose": "leisure",
        "Hotel name": hotel, "Room name": "Double Room", "Reservation state": state,
    }
    reservation.update(extra)
    return reservation


def _trip_stay(hotel, cc, start, end, address, term="TYPE_FLEXIBLE_5_DAYS", city=""):
    return {
        "start": start, "end": end, "reservation_type": "BOOKING_HOTEL",
        "hotel": {"name": hotel, "location": {"cc1": cc, "city": city, "address": {"value": address}}},
        "components": [{"component_id": 1, "id": 2, "payment_term": {"id": 16, "type": term}}],
    }


# A made-up report in the shape of a real one: services, topics, a dict of
# reviews keyed "0", "1"... with one key holding a list. Every property,
# place and person below is invented.
REPORT = {
    "BBGDPR": [],
    "CSAT-GDPR-CONNECTOR": [{"topic": "Customer Survey Data", "data": []}],
    "CS_TOOLING": [{"topic": "", "data": {"Email": EMAIL, "First name": "Jane", "City": "Springfield"}}],
    "USER_ACCOUNTS": [{"topic": "Phone", "data": [{"Phone": "+15550100"}]}],
    "WEB_MARKETING": [{"topic": "Subscriber Profile", "data": {EMAIL: {"Subscription IP Address": "192.0.2.1"}}}],
    "RESERVATION_SERVICE": {"topic": "User reservations", "data": [
        {"Date Last Updated": "2022-07-01 10:00:00", "Type": "Flight Reservation",
         "passengers": [{"Name": "Jane Doe", "Email": EMAIL}]},
        # A trip of two stays in a row (Italy), one of them reviewed.
        _reservation("Casa Prova", "2025-06-10", "2025-06-13", 3, "2025-03-01 10:00:00",
                     **{"Hotel reservation guest comments": "Arrivée vers 18 h."}),
        _reservation("Villa Esempio", "2025-06-13", "2025-06-15", 2, "2025-03-02 11:00:00"),
        # Another trip, in France, booked twice over the years.
        _reservation("Hôtel Exemple", "2024-02-01", "2024-02-02", 1, "2024-01-30 09:00:00",
                     **{"Travel purpose": "business"}),
        _reservation("Hôtel Exemple", "2025-09-01", "2025-09-03", 2, "2025-08-01 09:00:00"),
        # A booking cancelled, and an old stay no trip covers (no country).
        _reservation("Gîte Annulé", "2025-10-01", "2025-10-02", 1, "2025-07-01 09:00:00",
                     state="cancelled by guest", **{"Cancelled at": "2025-08-01 10:00:00"}),
        _reservation("Old Hostel", "2012-04-18", "2012-04-20", 2, "2012-03-01 08:00:00"),
    ]},
    "TRIPS_POWERHOUSE": [{"topic": "Trips", "data": [
        {"start": "2025-06-10T15:00:00+02:00", "end": "2025-06-15T10:00:00+02:00", "reservations": [
            _trip_stay("Villa Esempio", "it", "2025-06-13T15:00:00+02:00", "2025-06-15T10:00:00+02:00",
                       "Via Esempio 2", "TYPE_NON_REFUNDABLE"),
            _trip_stay("casa prova", "it", "2025-06-10T15:00:00+02:00", "2025-06-13T10:00:00+02:00",
                       "Via Prova 1", city="Città Prova"),
        ]},
        {"start": "2024-02-01T15:00:00+01:00", "end": "2024-02-02T11:00:00+01:00", "reservations": [
            _trip_stay("Hôtel Exemple", "fr", "2024-02-01T15:00:00+01:00", "2024-02-02T11:00:00+01:00",
                       "1 rue Exemple"),
        ]},
        {"start": "2025-09-01T15:00:00+02:00", "end": "2025-09-03T11:00:00+02:00", "reservations": [
            _trip_stay("Hôtel Exemple", "fr", "2025-09-01T15:00:00+02:00", "2025-09-03T11:00:00+02:00",
                       "1 rue Exemple"),
        ]},
        {"start": "2025-10-01T15:00:00+02:00", "end": "2025-10-02T11:00:00+02:00", "reservations": [
            _trip_stay("Gîte Annulé", "fr", "2025-10-01T15:00:00+02:00", "2025-10-02T11:00:00+02:00", "Lieu-dit"),
        ]},
    ]}],
    "REVIEWS": [
        {"topic": "Property reviews", "data": {
            "0": {"hotel_name": "Villa Esempio", "hotel_city": "golfo esempio", "completed": "2025-06-20 14:21:33",
                  "hotel_positive": "L&#39;accueil\r\nLa piscine", "hotel_negative": "Un peu loin",
                  "tips": "Le marché est Ã\xa0 200m", "title": "Très bien", "guest_name": "***",
                  "approved": 1, "suppressed": 0},
            "1": [{"hotel_name": "Hôtel Exemple", "hotel_city": "Paris (Île-de-France)",
                   "completed": "2025-09-05 10:00:00", "hotel_positive": "Calme", "hotel_negative": "",
                   "tips": "", "title": "", "guest_name": "***", "approved": "yes", "suppressed": ""}],
        }},
        {"topic": "Property photos", "data": {"0": [{"created": "2025-06-20 15:00:00", "meta_data": {
            "filename": "1234.jpg", "type": "file", "path": "", "value": "", "description": ""}}]}},
        {"topic": "Destination reviews", "data": {}},
    ],
    "SEARCH_V2": [{"topic": "Search Logs", "data": [
        {"date": "2025-02-01", "destination": "Ville Test", "checkin": "2025-06-10", "checkout": "2025-06-13",
         "adults": 2, "children": 1, "rooms": 1, "rank_order": "popularity", "visitor_country": "fr",
         "site_type": "android", "language": "FRENCH"},
        {"date": "2025-02-02", "destination": "Ville Test", "checkin": "2025-06-10", "checkout": "2025-06-13",
         "adults": 2, "children": 0, "rooms": 1, "rank_order": "price", "visitor_country": "fr",
         "site_type": "www", "language": "FRENCH"},
        {"date": "2025-02-03", "destination": None, "checkin": None, "checkout": None, "adults": 2,
         "children": 0, "rooms": 1, "rank_order": "", "visitor_country": "fr", "site_type": "mdot",
         "language": "FRENCH"},
    ]}],
    "FLIGHTS": [
        {"topic": "Bookings", "data": [{"Booking Status": "PRE_ORDER", "Booker Email": "***"}]},
        {"topic": "Flights", "data": [
            {"Flight Number": "XX 1234", "Departure Airport": "AAA", "Arrival Airport": "BBB",
             "Departure Date and Time": "2022-09-03T08:00:00", "Arrival Date and Time": "2022-09-03T09:15:00",
             "Cabin Class": "ECONOMY"},
        ]},
        {"topic": "Ancillaries", "data": [{"Product": "Checked in baggage",
                                           "Purchase Date": "2022-07-01T10:00:00.123456"}]},
    ],
    "CRBMS-GDPR-CONNECTOR": [{"topic": "Cars Bookings", "data": [{
        "quote": True, "book date": "2019-03-02 08:15:00", "firstname": "Jane", "lastname": "Doe",
        "phone": "+15550100", "email": EMAIL, "age": 30, "flight number": "XX0001",
        "pick up location": "Aéroport Test", "pick up time": "2019-04-06 10:00:00",
        "drop off location": "Aéroport Test", "drop off time": "2019-04-13 09:45:00",
    }]}],
    "WISHLIST": [{"topic": "Wishlist", "data": [
        {"name": "My next trip", "last_change": "2025-11-01T09:00:00", "hotels": [], "attractions": [],
         "flights": []},
        {"name": "Rêves", "last_change": "2024-02-10T18:00:00", "hotels": [
            {"hotel_name": "Resort Imaginaire", "created": "2024-02-10T18:00:00"}], "attractions": [],
         "flights": []},
    ]}],
    "TRIPS_PROMO_SERVICE": [{"topic": "Promotions offered", "data": [
        {"Benefit": "DISCOUNT", "Description": "Car genius discount", "OnProduct": "CAR"}]}],
}


def write_export(root: Path, report=None) -> Path:
    (root / "REVIEWS").mkdir(parents=True, exist_ok=True)
    (root / "report.json").write_text(json.dumps(report or REPORT, ensure_ascii=False), encoding="utf-8")
    (root / "REVIEWS" / "1234.jpg").write_bytes(b"\xff\xd8\xff")
    return root


@pytest.fixture()
def export(tmp_path):
    return write_export(tmp_path)


@pytest.fixture()
def items(export):
    return list(booking.BookingImporter().parse(export))


def by_type(items, item_type):
    return [item for item in items if item.item_type == item_type]


def stay(items, hotel, day, month=None):
    (found,) = [i for i in by_type(items, "booking_stay")
                if i.title == hotel and i.timestamp.day == day and month in (None, i.timestamp.month)]
    return found


def _rows(items):
    return [(i, item.timestamp, item.item_type, item.context, item.content, json.dumps(item.fields))
            for i, item in enumerate(items)]


def test_detected_as_booking(export, tmp_path_factory):
    assert importers.detect(export).key == "booking"
    other = tmp_path_factory.mktemp("not-booking")
    (other / "report.json").write_text('{"summary": []}', encoding="utf-8")
    assert not booking.BookingImporter().detect(other)


def test_stays_meet_their_trips(items):
    assert len(by_type(items, "booking_stay")) == 6  # the flight booking is not a stay
    first = stay(items, "Casa Prova", 10)
    assert first.timestamp == datetime(2025, 6, 10)
    assert first.author == "Italie" and first.content == "Italie"  # matched on the name, whatever its case
    f = first.fields
    assert (f["Code pays"], f["Ville"], f["Adresse"]) == ("IT", "Città Prova", "Via Prova 1")
    assert (f["Nuits"], f["Voyageurs"], f["Motif"], f["Statut"]) == ("3", "2", "Loisirs", "Confirmée")
    assert f["Réservé à l'avance"] == "101 jours" and f["Conditions d'annulation"].startswith("Annulation gratuite")
    assert f["Message à l'établissement"] == "Arrivée vers 18 h."
    second = stay(items, "Villa Esempio", 13)
    # The city a review gives, tidied; the trip both stays make.
    assert second.fields["Ville"] == "Golfo Esempio" and second.fields["Conditions d'annulation"] == "Non remboursable"
    assert first.fields["Voyage"] == second.fields["Voyage"] == "du 10/06/2025 au 15/06/2025"
    assert stay(items, "Hôtel Exemple", 1, 2).fields["Motif"] == "Affaires"
    old = stay(items, "Old Hostel", 18)
    assert "Pays" not in old.fields and old.author is None  # no trip covers it: counted, not placed


def test_a_cancelled_booking_keeps_its_type(items):
    canceled = stay(items, "Gîte Annulé", 1)
    assert canceled.fields["Annulée"] == "Oui" and canceled.fields["Statut"] == "Annulée par vous"
    assert canceled.fields["Annulé le"] == "01/08/2025" and "Voyage" not in canceled.fields
    assert booking.stay_state({"Reservation state": "no show waived fees"}) == (True, "Non présenté, sans frais")
    assert booking.stay_state({"Reservation state": "cancelled by bosuccessfulings invalid payment"})[1] == \
        "Annulée (paiement refusé)"
    # An anonymized state: the cancellation date tells.
    assert booking.stay_state({"Reservation state": "Calme.", "Cancelled at": "2025-01-01"}) == (True, "Annulée")


def test_identity_left_out(items):
    text = json.dumps([[i.title, i.content, i.author, i.fields, i.raw] for i in items], ensure_ascii=False)
    for private in (EMAIL, "192.0.2.1", "+15550100", "Jane", "1 Example Street", "Springfield"):
        assert private not in text, private


def test_reviews(items):
    reviews = sorted(by_type(items, "booking_review"), key=lambda r: r.timestamp)
    assert len(reviews) == 2  # one of them under a key holding a list
    review = reviews[0]
    assert review.title == "Très bien" and review.author == "Villa Esempio"
    assert review.fields["Points positifs"] == "L'accueil\nLa piscine"  # unescaped, Unix line ends
    assert review.fields["Conseil"] == "Le marché est à 200m"  # mis-decoded accent repaired
    assert review.fields["Séjour"] == "13/06/2025" and review.fields["Pays"] == "Italie"
    assert reviews[1].title == "Hôtel Exemple" and reviews[1].fields["Ville"] == "Paris"
    (photo,) = by_type(items, "booking_review_photo")
    assert photo.media == [("REVIEWS/1234.jpg", "photo")]


def test_searches_flights_rentals_and_lists(items):
    searches = by_type(items, "booking_search")
    assert len(searches) == 3
    first = min(searches, key=lambda s: s.timestamp)
    assert first.title == "Ville Test" and first.fields["Nuits"] == "3" and first.fields["Enfants"] == "1"
    assert first.fields["Appareil"] == "Application Android" and first.fields["Recherché à l'avance"] == "129 jours"
    assert max(searches, key=lambda s: s.timestamp).title == "Recherche sans destination"

    (flight,) = by_type(items, "booking_flight")
    assert flight.title == "AAA → BBB" and flight.fields["Durée"] == "75 min" and flight.fields["Classe"] == "Économique"
    assert len(by_type(items, "booking_flight_extra")) == 1
    (car,) = by_type(items, "booking_car_rental")
    assert car.title == "Location de voiture — Aéroport Test" and car.fields["Durée"] == "7 jours"
    assert "Restitution" not in car.fields  # the same place
    (saved,) = by_type(items, "booking_wishlist_item")
    assert saved.title == "Resort Imaginaire" and saved.fields["Liste"] == "Rêves"
    (promotion,) = by_type(items, "booking_promotion")
    assert promotion.timestamp is None and promotion.fields == {"Avantage": "Réduction", "Sur": "Location de voiture"}


def test_travel_stats(items):
    rows = _rows(by_type(items, "booking_stay"))
    kept, canceled = stats.split_stays(rows)
    assert (len(kept), len(canceled)) == (5, 1)
    d = stats.build_travel_dashboard(kept, "year")
    assert (d["total_stays"], d["total_nights"], d["countries"], d["trips"]) == (5, 10, 2, 4)
    assert d["season"]["series"][0]["data"][5] == 5  # June
    ranking = stats.build_travel_ranking(kept, "country", limit=None)
    assert [(e["label"], e["key"], e["nights"]) for e in ranking] == [("Italie", "IT", 5), ("France", "FR", 3)]
    assert stats.build_travel_ranking(kept, "country", locale="en")[0]["label"] == "Italy"
    assert stats.build_travel_map(ranking)["it"] == {"label": "Italie", "key": "IT", "nights": 5, "stays": 2}
    hotels = stats.build_travel_ranking(kept, "hotel")
    assert hotels[0]["label"] == "Hôtel Exemple" and hotels[0]["stays"] == 2
    bands = stats.build_travel_bands(kept)
    assert sum(bands["lead"]["series"][0]["data"]) == 5 and bands["length"]["series"][0]["data"][:3] == [1, 3, 1]
    trips = stats.build_trips(kept)
    # Latest first: September in France, then the two June stays in Italy.
    assert trips[0]["countries"] == ["France"] and trips[1]["nights"] == 5 and trips[1]["stays"] == 2
    assert trips[1]["end"] == datetime(2025, 6, 15) and trips[1]["cities"] == ["Città Prova", "Golfo Esempio"]
    # What a click on Italy, a trip or the cancelled count opens.
    assert len(stats.select_stays(rows, "country", "it")) == 2
    assert len(stats.select_stays(rows, "trip", "du 10/06/2025 au 15/06/2025")) == 2
    assert len(stats.select_stays(rows, canceled=True)) == 1
    assert len(stats.select_stays(rows, date_from=datetime(2025, 1, 1), date_to=datetime(2025, 12, 31))) == 3
    search = stats.build_search_dashboard(_rows(by_type(items, "booking_search")), "month")
    assert search["total"] == 3 and search["top"][0] == {"label": "Ville Test", "searches": 2,
                                                         "last": datetime(2025, 2, 2)}


def test_one_line_per_room_is_one_stay(tmp_path_factory):
    """Booking writes a reservation once per room, "Number of guests" the
    room's: three single rooms, one kept two nights longer, are one stay of
    five nights for three guests -- not three stays of nine nights."""
    report = json.loads(json.dumps(REPORT))
    lines = report["RESERVATION_SERVICE"]["data"]
    single = {"Number of guests": 1, "Room name": "Single Room", "Guest name": ""}
    lines[4].update(single, **{"Checkout date": "2025-09-06", "Number of nights": 5})
    for _ in range(2):
        lines.insert(5, dict(lines[4], **{"Checkout date": "2025-09-04", "Number of nights": 3}))
    root = write_export(tmp_path_factory.mktemp("export"), report)
    stays = by_type(list(booking.BookingImporter().parse(root)), "booking_stay")
    assert len(stays) == 6
    hotel = stay(stays, "Hôtel Exemple", 1, month=9)
    assert (hotel.fields["Nuits"], hotel.fields["Voyageurs"], hotel.fields["Chambres"]) == ("5", "3", "3")
    assert hotel.fields["Départ"] == "06/09/2025" and hotel.fields["Chambre"] == "Single Room"
    assert "Chambres" not in stay(stays, "Casa Prova", 10).fields  # one room: said nowhere
    kept, _ = stats.split_stays(_rows(stays))
    d = stats.build_travel_dashboard(kept, "year")
    assert (d["total_stays"], d["total_nights"]) == (5, 13)
    assert d["guest_nights"] == 2 * 8 + 3 * 5 and d["avg_guests"] == 2.2
    (september,) = [t for t in stats.build_trips(kept) if t["start"].month == 9]
    assert (september["guests"], september["rooms"], september["nights"]) == (3, 3, 5)
    assert stats.build_travel_ranking(kept, "hotel")[0]["guest_nights"] == 2 * 1 + 3 * 5


def test_a_booking_cancelled_since_the_last_export_is_not_counted_twice(tmp_path_factory):
    def signatures(report):
        root = write_export(tmp_path_factory.mktemp("export"), report)
        return {
            item.title: dedup.item_signature("booking", item.item_type, item.category, item.timestamp, item.title,
                                             item.content, item.author, item.context, json.dumps(item.fields))
            for item in booking.BookingImporter().parse(root) if item.item_type == "booking_stay"
        }

    later = json.loads(json.dumps(REPORT))
    villa = later["RESERVATION_SERVICE"]["data"][2]
    villa.update({"Reservation state": "cancelled by guest", "Cancelled at": "2025-05-01 10:00:00"})
    # ...which splits the trip, and a review written since names a city.
    later["REVIEWS"][0]["data"]["2"] = {"hotel_name": "Old Hostel", "hotel_city": "Somewhere",
                                       "completed": "2025-01-01 10:00:00"}
    before, after = signatures(REPORT), signatures(later)
    assert before == after


def test_wiring(items):
    assert [v.key for v in platforms.available_views(["booking_stay"])][:2] == ["overview", "travel"]
    assert platforms.get("booking").label == "Booking.com" and platforms.is_supported("booking")
    assert countries.name("IT") == "Italie" and countries.name("it", "en") == "Italy"
    assert countries.name("zz") is None
    world = (Path(__file__).resolve().parents[1] / "static" / "world.svg").read_text(encoding="utf-8")
    assert 'data-cc="fr"' in world and 'class="tiny" data-cc="mt"' in world  # Malta: too small, a dot


def test_influx_stays(items):
    series = next(s for s in influx_export.SERIES if s.measurement == "stay")
    assert series.database == "TravelStats" and "TravelStats" in influx_export.databases()
    rows = [influx_export.ExportRow((n, "booking", item.category, item.item_type, item.timestamp, item.context,
                                     item.content, json.dumps(item.fields)))
            for n, item in enumerate(by_type(items, "booking_stay"))]
    written = [row for row in rows if series.include(row)]
    assert len(written) == 5  # the cancelled booking is not a stay
    first = next(row for row in written if row.fields.get("Ville") == "Città Prova")
    assert series.tags(first) == {"source": "booking", "kind": "hotel", "country": "IT", "purpose": "leisure"}
    assert series.fields(first) == {"nights": 3, "stays": 1, "guests": 2}


def test_anonymized_copy_keeps_its_shape_and_imports_the_same(export, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("booking-anon")  # outside the export it reads
    dest = tmp_path / "anon.zip"
    assert anonymize.anonymize_export(export, dest, source_key="booking") == []
    with zipfile.ZipFile(dest) as zf:
        everything = zf.read("report.json").decode("utf-8")
        out = tmp_path / "anon"
        zf.extractall(out)
    for real in (EMAIL, "192.0.2.1", "Casa Prova", "Villa Esempio", "Hôtel Exemple", "Via Prova 1", "Ville Test",
                 "L&#39;accueil", "Aéroport Test", "Resort Imaginaire", "Jane"):
        assert real not in everything, real
    for vocabulary in ('"cc1": "it"', "cancelled by guest", "non-smoking", "TYPE_NON_REFUNDABLE", "android", '"1234.jpg"'):
        assert vocabulary in everything, vocabulary

    again = list(booking.BookingImporter().parse(out))
    original = list(booking.BookingImporter().parse(export))
    assert Counter(i.item_type for i in again) == Counter(i.item_type for i in original)
    stays = sorted(by_type(again, "booking_stay"), key=lambda s: s.timestamp)
    # Still matched to their trips (country kept, names replaced the same way).
    assert [s.fields.get("Code pays") for s in stays] == [None, "FR", "IT", "IT", "FR", "FR"]
    assert stays[2].fields["Voyage"] == stays[3].fields["Voyage"]
    assert sum(1 for s in stays if s.fields.get("Annulée")) == 1


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from app import processing
    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import ImportBatch, ImportStatus

    root = write_export(tmp_path_factory.mktemp("booking-export"))
    Base.metadata.create_all(engine)
    db = SessionLocal()
    batch = ImportBatch(original_filename="booking.zip", status=ImportStatus.parsing)
    db.add(batch)
    db.commit()
    processing._detect_and_parse(db, batch, root)
    db.close()
    with TestClient(app) as c:
        yield c


def test_pages_render(client):
    for path in ("/p/booking", "/p/booking/travel", "/p/booking/travel?granularity=month",
                 "/p/booking/travel?date_from=2030-01-01", "/p/booking/activity", "/browse?source=booking",
                 "/static/world.svg"):
        response = client.get(path)
        assert response.status_code == 200, path
    page = client.get("/p/booking/travel").text
    assert "Où vous avez dormi" in page and "Hôtel Exemple" in page and "Ville Test" in page
    assert "Golfo Esempio" in page and "Très bien" in page and "AAA → BBB" in page
    panel = client.get("/p/booking/travel/panel", params={"by": "city", "value": "Golfo Esempio"}).text
    assert "Villa Esempio" in panel and "Casa Prova" not in panel
    canceled = client.get("/p/booking/travel/panel", params={"canceled": "true"}).text
    assert "Gîte Annulé" in canceled and "Villa Esempio" not in canceled
