import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import anonymize, crud, dedup, importers, influx_export, platforms, stats  # noqa: E402
from app.importers import airbnb  # noqa: E402

EMAIL = "someone@example.invalid"
ME, HOST_A, HOST_B, HOST_C = 900001, 900101, 900102, 900103
FOLDER = "Airbnb_data_request_01Jan2026_GMT"


def _reservation(code, listing, host, start, nights, created, status="accepted", **extra):
    reservation = {
        "guestCurrency": "EUR", "confirmationCode": code, "isBringingPets": False,
        "guestProfileUrl": f"https://www.airbnb.com/users/show/{ME}", "numberOfGuests": 2, "numberOfAdults": 2,
        "numberOfChildren": 0, "numberOfInfants": 0, "numberOfPets": 0, "createdAt": created,
        "hostingUrl": f"https://www.airbnb.com/rooms/{listing}", "guestVatCountry": "FR", "nights": nights,
        "hostProfileUrl": f"https://www.airbnb.com/users/show/{host}", "startDate": start, "status": status,
        "updatedAt": created, "hostRespondeAt": created,
    }
    reservation.update(extra)
    return reservation


def _charge(code, micros, checkin, checkout, *answers, currency="EUR"):
    """A reservation's lodging record, then the processor's answers."""
    records = [{"amountMicros": str(micros), "currency": currency, "additionalAttributes": {
        "orderId": "ORDER-1", "customerIp": "192.0.2.1", "paypalReceiptDescription": "Hébergements sur Airbnb",
        "lodgingData": {"reservationId": code, "checkInDate": checkin, "checkOutDate": checkout,
                        "supportPhoneNumber": "+15550100"}}}]
    for answer in answers:
        attributes = {"eventType": answer[1:], "paymentNetwork": "PAYPAL"} if answer.startswith("!") \
            else {"processorResponseText": answer}
        records.append({"amountMicros": str(micros), "currency": currency, "additionalAttributes": attributes})
    return records


def _search(when, checkin, checkout, city=None, country=None):
    search = {"timeofsearch": when, "numberofnights": 0, "numberofguests": 0}
    if city:
        search.update({"city": city, "country": country, "state": "Région Test", "rawlocation": f"{city}, {country}",
                       "checkindate": checkin, "checkoutdate": checkout, "numberofguests": 2,
                       "searchlocationlatitude": 1.5, "searchlocationlongitude": 2.5})
    return search


def _message(when, account, text=None, account_type="user"):
    message = {"createdAt": when, "accountType": account_type, "id": 1, "isPrivate": False,
               "contentType": "TextContent", "userAgent": "Test/1.0"}
    if account is not None:
        message["accountId"] = account
    content = {"textContent": {"body": text}} if text else {
        "textAndReferenceContent": {"referenceType": "home_booking", "referenceId": "1"}}
    return {"message": message, "messageContent": content}


# A made-up export in the shape of a real one. Every place, listing, person
# and amount below is invented.
FILES = {
    "reservations.json": [{"bookingSessions": [{"createdAt": "2025-03-01T10:00:00.000Z",
                                                "primaryGuestProfileUrl": f"https://www.airbnb.com/users/show/{ME}"}],
                           "reservations": [
        # A trip of two stays in a row; the first placed by a search for its dates.
        _reservation("HMTEST0001", 1001, HOST_A, "2025-06-10", 3, "2025-03-01T10:00:00.000Z",
                     message="Arrivée vers 18 h."),
        _reservation("HMTEST0002", 1002, HOST_B, "2025-06-13", 2, "2025-03-02T11:00:00.000Z"),
        # The same listing again, another year.
        _reservation("HMTEST0003", 1001, HOST_A, "2025-09-01", 2, "2025-08-01T09:00:00.000Z", numberOfGuests=3,
                     numberOfAdults=2, numberOfChildren=1),
        # Cancelled and refunded; and an old one cancelled before any payment log.
        _reservation("HMTEST0004", 1004, HOST_C, "2025-10-01", 1, "2025-07-01T09:00:00.000Z", status="cancelled",
                     canceledAt="2025-08-01T10:00:00.000Z"),
        _reservation("OLD001", 1005, HOST_C, "2016-04-18", 2, "2016-03-01T08:00:00.000Z", status="cancelled",
                     canceledAt="2016-03-02T08:00:00.000Z"),
    ]}],
    "payment_processing.json": [[], {"transactionDetails": [
        *_charge("HMTEST0001", 300_000_000, "2025-06-10", "2025-06-13", "Insufficient Funds", "Approved"),
        {"amountMicros": "830000", "currency": "EUR", "additionalAttributes": "null"},
        *_charge("HMTEST0002", 150_500_000, "2025-06-13", "2025-06-15", "!CAPTURE"),
        *_charge("HMTEST0003", 210_000_000, "2025-09-01", "2025-09-03", "Approved"),
        *_charge("HMTEST0004", 99_990_000, "2025-10-01", "2025-10-02", "Approved", "!REFUND"),
        # Declined only: never charged.
        *_charge("HMNOPE0001", 50_000_000, "2025-11-01", "2025-11-02", "Authentication Required"),
    ]}],
    "search_history.json": [{"servicedata": [
        _search("2025-02-20 08:00:00", "2025-06-10", "2025-06-13", "Città Prova", "Italy"),
        _search("2025-02-21 08:00:00", "2025-06-10", "2025-06-13", "Città Prova", "Italy"),
        # Same dates, but searched after the booking: not what was booked.
        _search("2025-04-01 08:00:00", "2025-06-10", "2025-06-13", "Ville Test", "France"),
        _search("2025-07-20 08:00:00", "2025-09-01", "2025-09-04", "Ville Test", "France"),
        _search("2025-07-21 08:00:00", None, None),
    ]}],
    "reviews.json": [{"reviewsProvided": [{
        "reviewCategoryRatings": [{"ratingCategory": "CLEANLINESS", "ratingV2": 5},
                                  {"ratingCategory": "LOCATION", "ratingV2": 4}],
        "review": {"reviewerId": ME, "revieweeId": HOST_A, "entityId": 1001, "bookableId": 5001, "rating": 5,
                   "comment": "Logement calme et lumineux.", "response": "Merci !",
                   "submittedAt": "2025-06-15T09:00:00.000Z", "createdAt": "2025-06-13T12:00:00.000Z",
                   "reviewerRole": "GUEST", "revieweeRole": "HOST", "entityType": "HOME"},
        "reviewCategoryTags": [{"categoryType": "ACCURACY", "tagType": "GUEST_REVIEW_HOST_POSITIVE_LOOKED_LIKE_PHOTOS"},
                               {"categoryType": "AMENITY_WIRELESS_INTERNET", "tagType": "AMENITY_WIFI_NOT_FAST"},
                               {"categoryType": "GUEST_REVIEW_HOST_AREA",
                                "tagType": "GUEST_REVIEW_HOST_AREA_NEGATIVE_THINGS_TO_DO"}],
    }], "reviewsReceived": [{
        "reviewCategoryRatings": [{"ratingCategory": "COMMUNICATION", "ratingV2": 5}],
        "review": {"reviewerId": HOST_B, "revieweeId": ME, "bookableId": 5002, "comment": "Voyageuse discrète.",
                   "submittedAt": "2025-06-16T09:00:00.000Z", "isEntityRecommended": True,
                   "reviewerRole": "HOST", "revieweeRole": "GUEST"},
    }]}],
    "wishlists.json": [{"tripsData": [{"planId": 1, "uniquenessKey": "1-STAY-1"}], "wishlistData": [{
        "name": "Été entre amis", "wishlistId": 7, "inviteCode": "INVITE01", "isPrivate": True,
        "wishlistItemData": [
            {"pdpId": "2001", "pdpType": "HOME", "checkIn": "2026-05-22", "checkOut": "2026-05-24", "adults": 4,
             "children": 1, "infants": 0, "wishlistItemVoteData": [{"vote": "UPVOTE"}, {"vote": "UPVOTE"},
                                                                  {"vote": "DOWNVOTE"}],
             "wishlistItemNoteData": [{"noteContent": "Piscine !"}]},
            {"pdpId": "3001", "pdpType": "EXPERIENCE"},
        ]}]}],
    "messages.json": [{"messageThreads": [
        {"id": 11, "messageThreadParticipants": [{"accountId": ME, "accountType": "user"},
                                                 {"accountId": HOST_A, "accountType": "user"}],
         "messagesAndContents": [
             _message("2025-03-01T10:01:00.000Z", None, account_type="service"),
             _message("2025-03-01T10:02:00.000Z", ME, "Bonjour, nous arriverons vers 18 h."),
             _message("2025-03-01T11:00:00.000Z", HOST_A, "Parfait, à bientôt."),
         ]},
        {"id": 12, "messageThreadParticipants": [{"accountType": "service"}, {"accountId": ME, "accountType": "user"}],
         "messagesAndContents": [
             _message("2025-08-02T10:00:00.000Z", None, "Comment pouvons-nous vous aider ?", "service"),
             _message("2025-08-02T10:05:00.000Z", ME, "Une facture, s'il vous plaît."),
             {"message": {"createdAt": "2025-08-02T10:06:00.000Z", "accountType": "service",
                          "contentType": "MultipleChoicePromptContent"},
              "messageContent": {"multipleChoicePromptContent": {
                  "promptText": "Le problème est-il réglé ?",
                  "multipleChoiceOptions": [{"id": 1, "title": "Oui"}, {"id": 2, "title": "Non"}]}}},
         ]},
    ]}],
    "airbnb_customer_support.json": [{"supportEmails": [
        {"createdAt": "2025-08-03 09:00:00 UTC", "subject": "Votre demande", "body": "Bonjour, voici votre facture."},
    ]}],
    "profile_information.json": [{"user": {
        "id": ME, "firstName": "Jane", "lastName": "Doe", "email": EMAIL, "birthdate": "1990-01-01",
        "initialIp": "192.0.2.1", "mostRecentIp": "192.0.2.1", "createdAt": "2015-05-01T10:00:00.000Z",
        "preferredLocale": "fr", "nativeCurrency": "EUR"},
        "phoneNumbers": [{"number": "+15550100"}], "userProfileInfo": {"currentCity": "Springfield"}}],
    "activity_log.json": [{"sessionActivities": [
        {"createdAt": "2025-06-10T10:00:00.000Z", "ip": "192.0.2.1", "activityType": "login",
         "location": {"city": "Springfield", "latitude": 1.0, "longitude": 2.0}}]}],
    "payment_instruments.json": [{"paymentInstruments": [{"emailAddress": EMAIL}]}],
}


def write_export(root: Path, files=None) -> Path:
    folder = root / FOLDER / "json"
    folder.mkdir(parents=True, exist_ok=True)
    (root / FOLDER / "readme.txt").write_text("Read me", encoding="utf-8")
    for name, data in (files or FILES).items():
        (folder / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return root


@pytest.fixture()
def export(tmp_path):
    return write_export(tmp_path)


@pytest.fixture()
def items(export):
    return list(airbnb.AirbnbImporter().parse(export))


def by_type(items, item_type):
    return [item for item in items if item.item_type == item_type]


def stay(items, code):
    (found,) = [i for i in by_type(items, "airbnb_stay") if i.context == code]
    return found


def _rows(items):
    return [(i, item.timestamp, item.item_type, item.context, item.content, json.dumps(item.fields))
            for i, item in enumerate(items)]


def test_detected_as_airbnb_not_facebook(export, tmp_path_factory):
    assert importers.detect(export).key == "airbnb"  # its profile_information.json is not Meta's
    other = tmp_path_factory.mktemp("not-airbnb")
    (other / "json").mkdir()
    (other / "json" / "reservations.json").write_text('{"summary": []}', encoding="utf-8")
    assert not airbnb.AirbnbImporter().detect(other)


def test_stays_and_where_they_were(items):
    assert len(by_type(items, "airbnb_stay")) == 5
    first = stay(items, "HMTEST0001")
    assert first.timestamp == datetime(2025, 6, 10) and first.title == "Logement 1001"
    f = first.fields
    assert (f["Pays"], f["Code pays"], f["Ville"]) == ("Italie", "IT", "Città Prova")
    assert f["Lieu d'après"] == "vos recherches aux mêmes dates" and f["Annonce"].endswith("/rooms/1001")
    assert (f["Nuits"], f["Voyageurs"], f["Statut"], f["Départ"]) == ("3", "2", "Confirmée", "13/06/2025")
    assert f["Réservé à l'avance"] == "101 jours" and f["Message à l'hôte"] == "Arrivée vers 18 h."
    assert (f["Montant"], f["Prix par nuit"]) == ("300.00 EUR", "100.00 EUR")
    second = stay(items, "HMTEST0002")
    assert first.fields["Voyage"] == second.fields["Voyage"] == "du 10/06/2025 au 15/06/2025"
    assert "Pays" not in second.fields  # no search for its dates: counted, not placed
    # A search for other dates (one night more) does not place a stay.
    september = stay(items, "HMTEST0003")
    assert "Ville" not in september.fields and september.fields["Enfants"] == "1"


def test_a_cancelled_reservation_keeps_its_type(items):
    canceled = stay(items, "HMTEST0004")
    assert canceled.fields["Annulée"] == "Oui" and canceled.fields["Statut"] == "Annulée"
    assert canceled.fields["Remboursé"] == "99.99 EUR" and "Montant" not in canceled.fields
    assert "Voyage" not in canceled.fields
    assert airbnb.stay_state({"status": "denied"}) == (True, "Refusée par l'hôte")
    assert airbnb.stay_state({"status": "Calme.", "canceledAt": "2025-01-01"}) == (True, "Annulée")


def test_payments_and_refunds(items):
    payments = {p.context: p for p in by_type(items, "airbnb_payment")}
    assert set(payments) == {"HMTEST0001", "HMTEST0002", "HMTEST0003", "HMTEST0004"}  # never charged: none
    first = payments["HMTEST0001"]
    assert first.fields["Montant"] == "300.00 EUR" and first.fields["Tentatives refusées"] == "1"
    assert first.timestamp == datetime(2025, 3, 1, 10, 0) and first.title == "Séjour du 10/06/2025"
    assert payments["HMTEST0002"].fields["Mode de paiement"] == "PayPal"
    assert payments["HMTEST0004"].fields["Statut"] == "Remboursé"
    (refund,) = by_type(items, "airbnb_refund")
    assert refund.context == "HMTEST0004" and refund.fields["Montant remboursé"] == "99.99 EUR"
    assert refund.timestamp == datetime(2025, 8, 1, 10, 0)
    assert stats.purchase_category("airbnb_payment", first.fields) == "Hébergement"
    assert stats.purchase_line_type("airbnb") == "airbnb_payment"
    assert list(stats.purchase_group_dimensions("airbnb")) == ["category", "none", "city", "payment_method",
                                                               "status"]


def test_identity_left_out(items):
    text = json.dumps([[i.title, i.content, i.author, i.fields, i.raw] for i in items], ensure_ascii=False)
    for private in (EMAIL, "192.0.2.1", "+15550100", "Jane", "Doe", "Springfield", "1990-01-01", "Test/1.0",
                    f"users/show/{ME}"):
        assert private not in text, private
    (account,) = by_type(items, "airbnb_account")
    assert account.title == "Vous" and account.fields == {"Membre depuis": "01/05/2015", "Langue": "fr",
                                                          "Devise": "EUR"}


def test_reviews(items):
    (review,) = by_type(items, "airbnb_review")
    assert review.content == "Logement calme et lumineux." and review.context == "HMTEST0001"
    f = review.fields
    assert (f["Note"], f["Propreté"], f["Emplacement"], f["Réponse de l'hôte"]) == ("5/5", "5/5", "4/5", "Merci !")
    assert f["Points positifs"] == "Looked like photos"
    assert f["Points négatifs"] == "Wifi not fast, Things to do"
    assert (f["Séjour"], f["Ville"], f["Pays"]) == ("10/06/2025", "Città Prova", "Italie")
    (received,) = by_type(items, "airbnb_review_received")
    assert received.title == "Avis de l'hôte — séjour du 13/06/2025" and received.fields["Recommandé"] == "Oui"


def test_searches_lists_messages_and_support(items):
    searches = by_type(items, "airbnb_search")
    assert len(searches) == 5
    first = min(searches, key=lambda s: s.timestamp)
    assert first.title == "Città Prova, Italy" and first.fields["Nuits"] == "3" and first.fields["Pays"] == "Italie"
    assert first.fields["Recherché à l'avance"] == "110 jours"
    assert max(searches, key=lambda s: s.timestamp).title == "Recherche sans destination"

    home, experience = sorted(by_type(items, "airbnb_wishlist_item"), key=lambda i: i.title)
    assert experience.title == "Logement 2001" and home.title == "Expérience 3001"
    assert experience.fields["Votes"] == "2 pour, 1 contre" and experience.fields["Voyageurs"] == "5"
    assert experience.fields["Note"] == "Piscine !" and experience.content == "Été entre amis"

    messages = by_type(items, "message")
    assert Counter(m.context for m in messages) == {"Hôte — séjour du 10/06/2025": 2,
                                                    "Assistance Airbnb — 02/08/2025": 3}
    assert [m.author for m in messages] == ["Vous", "Hôte", "Airbnb", "Vous", "Airbnb"]
    assert messages[-1].content == "Le problème est-il réglé ?\n• Oui\n• Non"
    (email,) = by_type(items, "airbnb_support_email")
    assert email.title == "Votre demande" and email.timestamp == datetime(2025, 8, 3, 9, 0)


def test_travel_stats(items):
    rows = _rows(by_type(items, "airbnb_stay"))
    kept, canceled = stats.split_stays(rows)
    assert (len(kept), len(canceled)) == (3, 2)
    d = stats.build_travel_dashboard(kept, "year")
    assert (d["total_stays"], d["total_nights"], d["countries"], d["trips"]) == (3, 7, 1, 2)
    hotels = stats.build_travel_ranking(kept, "hotel")
    assert hotels[0]["label"] == "Logement 1001" and hotels[0]["stays"] == 2
    assert len(stats.select_stays(rows, "country", "it")) == 1
    search = stats.build_search_dashboard(_rows(by_type(items, "airbnb_search")), "month")
    assert search["total"] == 5 and search["top"][0]["label"] == "Città Prova, Italy"


def test_a_reservation_cancelled_since_the_last_export_is_not_counted_twice(tmp_path_factory):
    def signatures(files):
        root = write_export(tmp_path_factory.mktemp("export"), files)
        return {
            (item.item_type, item.context): dedup.item_signature(
                "airbnb", item.item_type, item.category, item.timestamp, item.title, item.content, item.author,
                item.context, json.dumps(item.fields))
            for item in airbnb.AirbnbImporter().parse(root)
            if item.item_type in ("airbnb_stay", "airbnb_payment", "airbnb_review")
        }

    later = json.loads(json.dumps(FILES))
    second = later["reservations.json"][0]["reservations"][1]
    second.update({"status": "cancelled", "canceledAt": "2025-05-01T10:00:00.000Z"})
    # ...which splits the trip; and a search made since places the September stay.
    later["search_history.json"][0]["servicedata"].append(
        _search("2025-07-25 08:00:00", "2025-09-01", "2025-09-03", "Ville Test", "France"))
    later["payment_processing.json"][1]["transactionDetails"].append(
        {"amountMicros": "150500000", "currency": "EUR", "additionalAttributes": {"eventType": "REFUND"}})
    before, after = signatures(FILES), signatures(later)
    assert set(before) == set(after)
    assert before == after


def test_wiring():
    assert [v.key for v in platforms.available_views(["airbnb_stay", "airbnb_payment", "message"])][:3] == \
        ["overview", "purchases", "travel"]
    assert platforms.get("airbnb").label == "Airbnb" and platforms.is_supported("airbnb")
    assert airbnb.country_code("Italy") == "it" and airbnb.country_code("Italie") == "it"
    assert airbnb.country_code("Atlantis") is None


def test_influx(items):
    rows = [influx_export.ExportRow((n, "airbnb", item.category, item.item_type, item.timestamp, item.context,
                                     item.content, json.dumps(item.fields)))
            for n, item in enumerate(items)]
    stays = next(s for s in influx_export.SERIES if s.measurement == "stay")
    written = [row for row in rows if row.item_type in stays.item_types and stays.include(row)]
    assert len(written) == 3
    first = next(row for row in written if row.context == "HMTEST0001")
    assert stays.tags(first) == {"source": "airbnb", "kind": "rental", "country": "IT", "purpose": None}
    assert stays.fields(first) == {"nights": 3, "stays": 1, "guests": 2}
    purchases = next(s for s in influx_export.SERIES if s.measurement == "purchase")
    payment = next(row for row in rows if row.item_type == "airbnb_payment")
    assert payment.item_type in purchases.item_types
    assert purchases.tags(payment) == {"source": "airbnb", "kind": "lodging", "department": "Hébergement",
                                       "currency": "EUR"}


def test_anonymized_copy_keeps_its_shape_and_imports_the_same(export, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("airbnb-anon")  # outside the export it reads
    dest = tmp_path / "anon.zip"
    assert anonymize.anonymize_export(export, dest, source_key="airbnb") == []
    with zipfile.ZipFile(dest) as zf:
        everything = "".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.endswith(".json"))
        out = tmp_path / "anon"
        zf.extractall(out)
    for real in (EMAIL, "192.0.2.1", "Jane", "Città Prova", "Ville Test", "HMTEST0001", "rooms/1001",
                 f"show/{HOST_A}", "Logement calme", "Été entre amis", "300000000", "Springfield", "+15550100"):
        assert real not in everything, real
    for vocabulary in ('"status": "accepted"', '"status": "cancelled"', '"country": "Italy"', "CLEANLINESS",
                       "GUEST_REVIEW_HOST_POSITIVE_LOOKED_LIKE_PHOTOS", '"eventType": "REFUND"', "UPVOTE"):
        assert vocabulary in everything, vocabulary

    assert importers.detect(out).key == "airbnb"
    again = list(airbnb.AirbnbImporter().parse(out))
    original = list(airbnb.AirbnbImporter().parse(export))
    assert Counter(i.item_type for i in again) == Counter(i.item_type for i in original)
    stays = sorted(by_type(again, "airbnb_stay"), key=lambda s: s.timestamp)
    # Still placed by its search, tied to its payment and its host's thread.
    assert [s.fields.get("Code pays") for s in stays] == [None, "IT", None, None, None]
    assert stays[1].fields["Voyage"] == stays[2].fields["Voyage"]
    assert sum(1 for s in stays if s.fields.get("Annulée")) == 2
    assert {p.context for p in by_type(again, "airbnb_payment")} == {s.context for s in stays[1:]}
    assert any(m.context.startswith("Hôte — séjour du") for m in by_type(again, "message"))
    assert by_type(again, "airbnb_review")[0].context == stays[1].context


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from app import processing
    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import ImportBatch, ImportStatus

    root = write_export(tmp_path_factory.mktemp("airbnb-export"))
    Base.metadata.create_all(engine)
    db = SessionLocal()
    batch = ImportBatch(original_filename="airbnb.zip", status=ImportStatus.parsing)
    db.add(batch)
    db.commit()
    processing._detect_and_parse(db, batch, root)
    assert crud.get_me_candidate(db, "airbnb") == "Vous"
    db.close()
    with TestClient(app) as c:
        yield c


def test_pages_render(client):
    for path in ("/p/airbnb", "/p/airbnb/travel", "/p/airbnb/travel?granularity=month", "/p/airbnb/purchases",
                 "/p/airbnb/messaging", "/p/airbnb/conversations", "/p/airbnb/activity", "/browse?source=airbnb"):
        response = client.get(path)
        assert response.status_code == 200, path
    page = client.get("/p/airbnb/travel").text
    assert "Où vous avez dormi" in page and "Logement 1001" in page and "Città Prova" in page
    assert "Logement calme et lumineux." in page and "recherche faite pour ses dates exactes" in page
    assert "Réservés sur" not in page  # no flights nor cars on Airbnb
    panel = client.get("/p/airbnb/travel/panel", params={"canceled": "true"}).text
    assert "Logement 1004" in panel and "Logement 1002" not in panel
    assert "item_type=airbnb_stay" in panel
    assert "300" in client.get("/p/airbnb/purchases").text
