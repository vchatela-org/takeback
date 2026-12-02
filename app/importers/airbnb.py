"""Airbnb's data export ("Compte › Confidentialité › Demander vos données
personnelles", airbnb.com/privacy/manage-your-data).

The archive is a folder `Airbnb_data_request_<date>_GMT/` holding a
`readme.txt`, a `json/` folder (one file per category: `reservations.json`,
`messages.json`, `reviews.json`...) and the pictures uploaded (`images/`).
Each JSON file is a list of blocks, each block a dict holding one or more
lists of records under a camelCase name (`[{"reservations": [...],
"bookingSessions": [...]}]`). The shapes below were read off a real guest's
export (12/2026); a category with no data is a file left out, or a block
with nothing in it.

What is read, and what is not:

| File › list | Becomes |
|---|---|
| `reservations.json` › reservations | `airbnb_stay` (one cancelled, declined or expired says so under "Annulée") |
| `payment_processing.json` › transactionDetails | `airbnb_payment` (what a reservation was charged), `airbnb_refund` (what came back) |
| `reviews.json` › reviewsProvided | `airbnb_review` (yours, with its ratings and the host's answer) |
| `reviews.json` › reviewsReceived | `airbnb_review_received` (a host's on you) |
| `search_history.json` › servicedata | `airbnb_search` |
| `wishlists.json` › wishlistData | `airbnb_wishlist_item` |
| `messages.json` › messageThreads | `message` (one conversation per thread: the Messagerie and Conversations tabs) |
| `airbnb_customer_support.json` › supportEmails | `airbnb_support_email` |
| `profile_information.json` › user | `airbnb_account` (only who "Vous" is and when the account was opened) |

Left out on purpose: the profile's identity (name, birth date, e-mail,
phones, address, IP addresses, the profile photo), `activity_log.json`
(every login, with its IP address and where it was), the payment
instruments, `search_telemetry_signals.json`, the chargebacks, referral
codes, coupons and payee profiles, the trips of `wishlists.json` (each a
reservation already read) and the booking sessions (the same reservations
again).

Four points need a word of explanation:

* **Where a stay was.** A reservation names its listing (`/rooms/<id>`),
  never a place. The only place the export ties to one is a search made for
  exactly its dates: a stay whose check-in and check-out a search before the
  booking also had takes that search's city and country ("Lieu d'après"
  says so). Another stay has no country: it is counted, not placed.

* **What was paid.** `payment_processing.json` has no dates, only the
  processor's log in order: a record naming a reservation (its lodging data)
  opens that reservation's attempts, and the records after it -- declined,
  approved, captured, refunded -- are its. A reservation with an approved or
  captured attempt was charged its amount; a refund event gives some or all
  of it back. A charge is dated when the reservation was made, a refund
  when it was cancelled.

* **Messages.** The export gives no names, only account ids: your messages
  are written by "Vous", a host's by "Hôte", Airbnb's own by "Airbnb". A
  thread with a reservation's host is named after that stay.

* **What a later export may change** stays out of what identifies a stay
  (app/dedup.py): a cancellation, the trip it belongs to, its place, what
  was paid -- so importing next year's export does not count a stay twice.
"""
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from app import countries
from app.importers.base import BaseImporter, NormalizedItem
from app.importers.registry import register

STAY_TYPE = "airbnb_stay"
PAYMENT_TYPE = "airbnb_payment"
REFUND_TYPE = "airbnb_refund"
REVIEW_TYPE = "airbnb_review"
REVIEW_RECEIVED_TYPE = "airbnb_review_received"
SEARCH_TYPE = "airbnb_search"
WISHLIST_TYPE = "airbnb_wishlist_item"
SUPPORT_TYPE = "airbnb_support_email"
ACCOUNT_TYPE = "airbnb_account"

# The fields the travel views read (app/stats.py), named as Booking's are.
HOTEL_FIELD = "Établissement"
COUNTRY_FIELD = "Pays"
COUNTRY_CODE_FIELD = "Code pays"
CITY_FIELD = "Ville"
NIGHTS_FIELD = "Nuits"
GUESTS_FIELD = "Voyageurs"
LEAD_FIELD = "Réservé à l'avance"
CANCELED_FIELD = "Annulée"
TRIP_FIELD = "Voyage"
# The category an Airbnb payment falls under in the Achats tab.
SERVICE_FIELD = "Type"
SERVICE = "Hébergement"

# How the owner's messages are signed (owner_item_type's title).
ME = "Vous"
HOST = "Hôte"
AIRBNB = "Airbnb"
OTHER = "Autre participant"

JSON_DIR = "json"
# Files only Airbnb's export has, and a list each holds. One is enough: the
# request page lets you pick categories, and an empty one is left out.
_KNOWN_FILES = {
    "reservations.json": "reservations", "search_history.json": "servicedata", "wishlists.json": "wishlistData",
    "messages.json": "messageThreads", "reviews.json": "reviewsProvided",
    "payment_processing.json": "transactionDetails",
}

_ROOM_RE = re.compile(r"/rooms/(\d+)")
_USER_RE = re.compile(r"/users/show/(\d+)")
# Airbnb's vocabulary has this shape ("accepted", "CLEANLINESS", "HOME",
# "GUEST_REVIEW_HOST_POSITIVE_FELT_AT_HOME"): a replaced sentence does not.
_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(?: [A-Za-z0-9_-]+){0,7}$")
_CANCELED_RE = re.compile(r"cancel|denied|declin|expired|refus", re.IGNORECASE)
_STATUSES = {
    "accepted": "Confirmée", "cancelled": "Annulée", "canceled": "Annulée", "denied": "Refusée par l'hôte",
    "declined": "Refusée par l'hôte", "expired": "Expirée", "pending": "En attente",
}
_RATINGS = {
    "OVERALL": "Note globale", "CLEANLINESS": "Propreté", "ACCURACY": "Précision", "CHECKIN": "Accueil",
    "COMMUNICATION": "Communication", "LOCATION": "Emplacement", "VALUE": "Qualité-prix",
    "RESPECT_HOUSE_RULES": "Respect du règlement",
}
_PDP_TYPES = {"HOME": "Logement", "EXPERIENCE": "Expérience", "SERVICE": "Service"}
_VOTES = {"UPVOTE": "pour", "DOWNVOTE": "contre"}
_NETWORKS = {"PAYPAL": "PayPal", "MASTERCARD": "Mastercard", "VISA": "Visa", "AMEX": "American Express",
             "AMERICAN_EXPRESS": "American Express", "CB": "Carte bancaire"}
# A processor's answer for an attempt that went through.
_APPROVED = {"approved", "processed"}
# A review tag's prefix, before what it says ("LOOKED_LIKE_PHOTOS").
_TAG_PREFIX_RE = re.compile(r"^(?:GUEST_REVIEW_HOST_(?:[A-Z]+_)?)?(?P<polarity>POSITIVE|NEGATIVE)_")
# Keys a reservation keeps out of `raw`: the guest's own profile.
_IDENTITY_KEYS = {"guestProfileUrl", "primaryGuestProfileUrl", "userProfileUrl"}


# ────────────────────────────────────────────────
# Reading values
# ────────────────────────────────────────────────

def parse_datetime(value: Any) -> Optional[datetime]:
    """An Airbnb date: "2024-05-01", "2024-05-01T09:30:00.000Z",
    "2024-05-01 09:30:00", "2024-05-01 09:30:00 UTC" -- in UTC, kept without
    its zone like every timestamp in the app. Anything else is absent."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(" UTC"):
        text = text[:-4] + "+00:00"
    text = text.replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return when


def parse_day(value: Any) -> Optional[date]:
    when = parse_datetime(value)
    return when.date() if when else None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _count(value: Any) -> Optional[str]:
    number = _number(value)
    return str(int(number)) if number and number > 0 else None


def _word(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and _WORD_RE.match(text) else None


def _text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    return text or None


def _day_label(value: Optional[date]) -> Optional[str]:
    return value.strftime("%d/%m/%Y") if value else None


def _days(value: Optional[int]) -> Optional[str]:
    if value is None:
        return None
    return f"{value} jour{'s' if abs(value) > 1 else ''}"


def _money(value: Optional[float], currency: Optional[str]) -> Optional[str]:
    """Stored the way every other amount in the app is ("9.99 EUR")."""
    if value is None:
        return None
    return f"{value:.2f} {currency}" if currency else f"{value:.2f}"


def _micros(value: Any) -> Optional[float]:
    """An amount in millionths ("123450000" -> 123.45)."""
    number = _number(value)
    return round(number / 1_000_000, 2) if number is not None else None


def _clean(fields: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in fields.items() if v not in (None, "")}


def _humanize(word: Optional[str], labels: Dict[str, str]) -> Optional[str]:
    if not word:
        return None
    return labels.get(word) or labels.get(word.upper()) or word.replace("_", " ").capitalize()


def listing_id(url: Any) -> Optional[str]:
    match = _ROOM_RE.search(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def user_id(url: Any) -> Optional[str]:
    match = _USER_RE.search(url) if isinstance(url, str) else None
    return match.group(1) if match else None


def listing_label(listing: Optional[str]) -> Optional[str]:
    return f"Logement {listing}" if listing else None


def listing_url(listing: Optional[str]) -> Optional[str]:
    return f"https://www.airbnb.com/rooms/{listing}" if listing else None


_COUNTRY_CODES: Dict[str, str] = {}


def country_code(name: Any) -> Optional[str]:
    """A country as Airbnb's searches name it ("France", "Italy"), back to
    its ISO code; None for a name app/countries.py does not know."""
    if not _COUNTRY_CODES:
        for code, names in countries.NAMES.items():
            for spelled in names:
                _COUNTRY_CODES.setdefault(spelled.casefold(), code)
        _COUNTRY_CODES.update({"united states": "us", "usa": "us", "uk": "gb", "czech republic": "cz"})
    return _COUNTRY_CODES.get(name.strip().casefold()) if isinstance(name, str) else None


def stay_state(reservation: Dict) -> Tuple[bool, Optional[str]]:
    """(cancelled, the status shown). An unknown status (an anonymized
    copy) leaves the cancellation date to tell."""
    status = _word(reservation.get("status"))
    canceled = bool(status and _CANCELED_RE.search(status)) or bool(parse_datetime(reservation.get("canceledAt")))
    if status is None:
        return canceled, "Annulée" if canceled else None
    label = _STATUSES.get(status.lower()) or status.replace("_", " ").capitalize()
    if canceled and label == "Confirmée":
        label = "Annulée"
    return canceled, label


def review_tag(tag_type: Any) -> Optional[Tuple[bool, str]]:
    """(positive, what it says) for one of a review's tags:
    "GUEST_REVIEW_HOST_POSITIVE_FELT_AT_HOME" -> (True, "Felt at home"). A
    tag with no polarity ("AMENITY_WIFI_NOT_FAST") reads as a negative."""
    word = _word(tag_type)
    if not word:
        return None
    match = _TAG_PREFIX_RE.match(word)
    if match:
        rest = word[match.end():]
        return match.group("polarity") == "POSITIVE", rest.replace("_", " ").capitalize()
    rest = re.sub(r"^AMENITY_", "", word)
    return False, rest.replace("_", " ").capitalize()


# ────────────────────────────────────────────────
# The export's layout
# ────────────────────────────────────────────────

def find_json_dir(root: Path) -> Optional[Path]:
    """The `json/` folder of the export, at the archive's top or one or two
    levels down."""
    for depth in ("", "*/", "*/*/"):
        for path in sorted(root.glob(f"{depth}{JSON_DIR}")):
            if path.is_dir() and any((path / name).is_file() for name in _KNOWN_FILES):
                return path
    return None


def load(directory: Path, name: str) -> List[Dict]:
    """One file's blocks (an empty list for a file absent or unreadable)."""
    path = directory / name
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = [data]
    return [block for block in data if isinstance(block, dict)] if isinstance(data, list) else []


def section(blocks: List[Dict], key: str) -> List[Dict]:
    """Every record of one list, across the file's blocks."""
    records: List[Dict] = []
    for block in blocks:
        value = block.get(key)
        if isinstance(value, dict):
            records.append(value)
        elif isinstance(value, list):
            records.extend(v for v in value if isinstance(v, dict))
    return records


# ────────────────────────────────────────────────
# Payments
# ────────────────────────────────────────────────

def payments(transactions: List[Dict]) -> Dict[str, Dict]:
    """Confirmation code -> {amount, currency, paid, refunded, declined,
    method}, from the processor's log (see the module docstring)."""
    out: Dict[str, Dict] = {}
    current: Optional[Dict] = None
    for record in transactions:
        attributes = record.get("additionalAttributes")
        if not isinstance(attributes, dict):
            continue  # "null": nothing to read
        amount = _micros(record.get("amountMicros"))
        lodging = attributes.get("lodgingData")
        code = lodging.get("reservationId") if isinstance(lodging, dict) else None
        if isinstance(code, str) and code.strip():
            current = out.setdefault(code.strip(), {
                "amount": None, "currency": None, "paid": False, "refunded": 0.0, "declined": 0, "method": None})
            if amount is not None:
                current["amount"] = max(current["amount"] or 0.0, amount)
            current["currency"] = current["currency"] or _word(record.get("currency"))
            continue
        if current is None:
            continue
        event = (_word(attributes.get("eventType")) or "").upper()
        answer = (_word(attributes.get("processorResponseText")) or "").lower()
        network = _word(attributes.get("paymentNetwork"))
        if network:
            current["method"] = _humanize(network.upper(), _NETWORKS)
        if event == "REFUND":
            current["refunded"] += amount or 0.0
        elif event == "CAPTURE" or answer in _APPROVED:
            current["paid"] = True
        elif answer:
            current["declined"] += 1
    for entry in out.values():
        if entry["amount"] is not None:
            entry["refunded"] = round(min(entry["refunded"], entry["amount"]), 2)
    return out


# ────────────────────────────────────────────────
# The importer
# ────────────────────────────────────────────────

@register
class AirbnbImporter(BaseImporter):
    key = "airbnb"
    label = "Airbnb"
    type_labels = {
        STAY_TYPE: "Séjour",
        PAYMENT_TYPE: "Paiement",
        REFUND_TYPE: "Remboursement",
        REVIEW_TYPE: "Avis",
        REVIEW_RECEIVED_TYPE: "Avis reçu",
        SEARCH_TYPE: "Recherche",
        WISHLIST_TYPE: "Favori",
        SUPPORT_TYPE: "E-mail de l'assistance",
        ACCOUNT_TYPE: "Compte",
    }
    owner_item_type = ACCOUNT_TYPE

    def detect(self, root: Path) -> bool:
        directory = find_json_dir(root)
        if directory is None:
            return False
        return any(section(load(directory, name), key) for name, key in _KNOWN_FILES.items())

    def parse(self, root: Path) -> Iterator[NormalizedItem]:
        directory = find_json_dir(root)
        if directory is None:
            return
        reservations = section(load(directory, "reservations.json"), "reservations")
        searches = section(load(directory, "search_history.json"), "servicedata")
        paid = payments(section(load(directory, "payment_processing.json"), "transactionDetails"))
        profile = (section(load(directory, "profile_information.json"), "user") or [{}])[0]
        stays = list(self._stays(reservations, searches, paid))
        yield from stays
        by_code = {stay.context: stay for stay in stays if stay.context}
        hosts: Dict[str, List[Dict]] = {}
        for reservation in reservations:
            host = user_id(reservation.get("hostProfileUrl"))
            if host:
                hosts.setdefault(host, []).append(reservation)
        reviews = load(directory, "reviews.json")
        for parse in (
            lambda: self._payments(paid, by_code),
            lambda: self._reviews(section(reviews, "reviewsProvided"), stays),
            lambda: self._reviews_received(section(reviews, "reviewsReceived"), stays, hosts),
            lambda: self._searches(searches),
            lambda: self._wishlists(section(load(directory, "wishlists.json"), "wishlistData")),
            lambda: self._messages(section(load(directory, "messages.json"), "messageThreads"),
                                   self._owner(profile, reservations), hosts, by_code),
            lambda: self._support(section(load(directory, "airbnb_customer_support.json"), "supportEmails")),
            lambda: self._account(profile),
        ):
            try:
                yield from parse()
            except Exception:
                continue

    # -- reservations.json: one stay each, placed by a search for its dates

    @staticmethod
    def _place(reservation: Dict, checkin: date, checkout: date, searches: List[Dict]) -> Dict[str, Optional[str]]:
        """The city and country of the searches made, before the booking,
        for exactly this stay's dates; the one searched most if several."""
        booked = parse_datetime(reservation.get("createdAt"))
        tally: Dict[Tuple[str, str], List] = {}
        for search in searches:
            if parse_day(search.get("checkindate")) != checkin or parse_day(search.get("checkoutdate")) != checkout:
                continue
            when = parse_datetime(search.get("timeofsearch"))
            if booked and when and when > booked + timedelta(days=1):
                continue
            city, country = _text(search.get("city")), _text(search.get("country"))
            if not city and not country:
                continue
            entry = tally.setdefault(((city or "").casefold(), (country or "").casefold()), [0, city, country])
            entry[0] += 1
        if not tally:
            return {}
        _n, city, country = max(tally.values(), key=lambda e: e[0])
        return {"city": city, "country": country, "code": country_code(country)}

    def _stays(self, reservations: List[Dict], searches: List[Dict], paid: Dict[str, Dict]) -> Iterator[NormalizedItem]:
        rows = []
        for reservation in reservations:
            checkin = parse_day(reservation.get("startDate"))
            if checkin is None:
                continue
            nights = _number(reservation.get("nights"))
            checkout = checkin + timedelta(days=int(nights)) if nights and nights > 0 else None
            canceled, status = stay_state(reservation)
            rows.append((checkin, checkout, canceled, status, reservation))
        rows.sort(key=lambda r: (r[0], r[1] or r[0]))

        # Trips: runs of stays one after the other (each arrival no more than
        # a day after the previous departure), as Booking's are.
        trip_of: Dict[int, Tuple[date, date]] = {}
        current: Optional[List] = None
        for index, (checkin, checkout, canceled, _status, _r) in enumerate(rows):
            if canceled:
                continue
            end = checkout or checkin
            if current and checkin <= current[1] + timedelta(days=1):
                current[1] = max(current[1], end)
                current[2].append(index)
            else:
                current = [checkin, end, [index]]
            for i in current[2]:
                trip_of[i] = (current[0], current[1])

        for index, (checkin, checkout, canceled, status, reservation) in enumerate(rows):
            try:
                yield self._stay(reservation, checkin, checkout, canceled, status, searches, paid,
                                 trip_of.get(index))
            except Exception:
                continue

    def _stay(self, reservation: Dict, checkin: date, checkout: Optional[date], canceled: bool,
              status: Optional[str], searches: List[Dict], paid: Dict[str, Dict],
              trip: Optional[Tuple[date, date]]) -> NormalizedItem:
        code = _text(reservation.get("confirmationCode"))
        listing = listing_id(reservation.get("hostingUrl"))
        place = self._place(reservation, checkin, checkout, searches) if checkout else {}
        country = countries.name(place["code"]) if place.get("code") else place.get("country")
        nights = _number(reservation.get("nights"))
        created = parse_datetime(reservation.get("createdAt"))
        lead = (checkin - created.date()).days if created and created.date() <= checkin else None
        payment = paid.get(code or "") or {}
        charged = payment.get("amount") if payment.get("paid") else None
        net = round(charged - payment.get("refunded", 0.0), 2) if charged is not None else None
        currency = payment.get("currency") or _word(reservation.get("guestCurrency"))
        fields = {
            HOTEL_FIELD: listing_label(listing),
            "Annonce": listing_url(listing),
            COUNTRY_FIELD: country,
            COUNTRY_CODE_FIELD: place["code"].upper() if place.get("code") else None,
            CITY_FIELD: place.get("city"),
            "Lieu d'après": "vos recherches aux mêmes dates" if place else None,
            "Arrivée": _day_label(checkin),
            "Départ": _day_label(checkout),
            NIGHTS_FIELD: str(int(nights)) if nights is not None and nights >= 0 else None,
            GUESTS_FIELD: _count(reservation.get("numberOfGuests")),
            "Adultes": _count(reservation.get("numberOfAdults")),
            "Enfants": _count(reservation.get("numberOfChildren")),
            "Bébés": _count(reservation.get("numberOfInfants")),
            "Animaux": _count(reservation.get("numberOfPets")),
            "Statut": status,
            "Réservé le": created.strftime("%d/%m/%Y %H:%M") if created else None,
            LEAD_FIELD: _days(lead),
            CANCELED_FIELD: "Oui" if canceled else None,
            "Annulé le": _day_label(parse_day(reservation.get("canceledAt"))),
            TRIP_FIELD: f"du {_day_label(trip[0])} au {_day_label(trip[1])}" if trip else None,
            "Montant": _money(net, currency) if net else None,
            "Remboursé": _money(payment.get("refunded"), currency) if charged and payment.get("refunded") else None,
            "Prix par nuit": _money(net / nights, currency) if net and nights and not canceled else None,
            "Message à l'hôte": _text(reservation.get("message")),
        }
        return NormalizedItem(
            item_type=STAY_TYPE,
            category="Séjours",
            timestamp=datetime.combine(checkin, datetime.min.time()),
            title=listing_label(listing) or "Séjour",
            context=code,
            fields=_clean(fields),
            raw={k: v for k, v in reservation.items() if k not in _IDENTITY_KEYS},
        )

    # -- payment_processing.json: the Achats tab

    def _payments(self, paid: Dict[str, Dict], stays: Dict[str, NormalizedItem]) -> Iterator[NormalizedItem]:
        for code, payment in paid.items():
            amount, currency = payment.get("amount"), payment.get("currency")
            if not payment.get("paid") or not amount:
                continue
            stay = stays.get(code)
            f = stay.fields if stay else {}
            raw_stay = stay.raw if stay else {}
            booked = parse_datetime(raw_stay.get("createdAt"))
            title = f"Séjour du {f['Arrivée']}" if f.get("Arrivée") else "Séjour Airbnb"
            yield NormalizedItem(
                item_type=PAYMENT_TYPE,
                category="Paiements",
                timestamp=booked or (stay.timestamp if stay else None),
                title=title,
                content=f.get(HOTEL_FIELD),
                context=code,
                fields=_clean({
                    "Montant": _money(amount, currency),
                    SERVICE_FIELD: SERVICE,
                    "Logement": f.get(HOTEL_FIELD),
                    "Arrivée": f.get("Arrivée"),
                    NIGHTS_FIELD: f.get(NIGHTS_FIELD),
                    "Ville": f.get(CITY_FIELD),
                    "Mode de paiement": payment.get("method"),
                    "Statut": "Remboursé" if payment.get("refunded") and payment["refunded"] >= amount
                    else "Remboursé en partie" if payment.get("refunded") else "Payé",
                    "Tentatives refusées": str(payment["declined"]) if payment.get("declined") else None,
                }),
                raw={"confirmationCode": code, "amount": amount, "currency": currency},
            )
            if payment.get("refunded"):
                canceled = parse_datetime(raw_stay.get("canceledAt"))
                yield NormalizedItem(
                    item_type=REFUND_TYPE,
                    category="Paiements",
                    timestamp=canceled or booked or (stay.timestamp if stay else None),
                    title=f"Remboursement — {title.lower() if title.startswith('Séjour du') else title}",
                    content=f.get(HOTEL_FIELD),
                    context=code,
                    fields=_clean({
                        "Montant remboursé": _money(payment["refunded"], currency),
                        "Logement": f.get(HOTEL_FIELD),
                        "Arrivée": f.get("Arrivée"),
                    }),
                    raw={"confirmationCode": code, "refunded": payment["refunded"], "currency": currency},
                )

    # -- reviews.json

    @staticmethod
    def _ratings(review: Dict) -> Dict[str, str]:
        ratings = {}
        for entry in review.get("reviewCategoryRatings") or []:
            if not isinstance(entry, dict):
                continue
            category, value = _word(entry.get("ratingCategory")), _number(entry.get("ratingV2"))
            if category and value is not None:
                ratings[_humanize(category, _RATINGS)] = f"{int(value)}/5"
        return ratings

    @staticmethod
    def _stay_of(stays: List[NormalizedItem], when: Optional[datetime], listing: Optional[str] = None,
                 host: Optional[str] = None) -> Optional[NormalizedItem]:
        """The stay a review is about: the last one, before it, at that
        listing (or with that host)."""
        found = None
        for stay in sorted(stays, key=lambda s: s.timestamp):
            if stay.fields.get(CANCELED_FIELD):
                continue
            if listing and listing_id(stay.fields.get("Annonce")) != listing:
                continue
            if host and user_id((stay.raw or {}).get("hostProfileUrl")) != host:
                continue
            if when is None or stay.timestamp <= when:
                found = stay
        return found

    def _reviews(self, reviews: List[Dict], stays: List[NormalizedItem]) -> Iterator[NormalizedItem]:
        for entry in reviews:
            review = entry.get("review") if isinstance(entry.get("review"), dict) else {}
            when = parse_datetime(review.get("submittedAt") or review.get("createdAt"))
            listing = str(review.get("entityId")) if review.get("entityId") is not None else None
            stay = self._stay_of(stays, when, listing=listing)
            liked, disliked = [], []
            for tag in entry.get("reviewCategoryTags") or []:
                read = review_tag(tag.get("tagType")) if isinstance(tag, dict) else None
                if read:
                    (liked if read[0] else disliked).append(read[1])
            rating = _number(review.get("rating"))
            fields = {
                "Logement": listing_label(listing),
                CITY_FIELD: stay.fields.get(CITY_FIELD) if stay else None,
                COUNTRY_FIELD: stay.fields.get(COUNTRY_FIELD) if stay else None,
                "Note": f"{int(rating)}/5" if rating is not None else None,
                **self._ratings(entry),
                "Points positifs": ", ".join(liked) or None,
                "Points négatifs": ", ".join(disliked) or None,
                "Réponse de l'hôte": _text(review.get("response")),
                "Séjour": stay.fields.get("Arrivée") if stay else None,
            }
            yield NormalizedItem(
                item_type=REVIEW_TYPE,
                category="Avis",
                timestamp=when,
                title=listing_label(listing) or "Avis",
                content=_text(review.get("comment")),
                author=listing_label(listing),
                context=stay.context if stay else None,
                fields=_clean(fields),
                raw=entry,
            )

    def _reviews_received(self, reviews: List[Dict], stays: List[NormalizedItem],
                          hosts: Dict[str, List[Dict]]) -> Iterator[NormalizedItem]:
        for entry in reviews:
            review = entry.get("review") if isinstance(entry.get("review"), dict) else {}
            when = parse_datetime(review.get("submittedAt") or review.get("createdAt"))
            reviewer = str(review.get("reviewerId")) if review.get("reviewerId") is not None else None
            stay = self._stay_of(stays, when, host=reviewer) if reviewer in hosts else None
            rating = _number(review.get("rating"))
            fields = {
                "Logement": stay.fields.get(HOTEL_FIELD) if stay else None,
                "Note": f"{int(rating)}/5" if rating is not None else None,
                **self._ratings(entry),
                "Recommandé": "Oui" if review.get("isEntityRecommended") is True else None,
                "Votre réponse": _text(review.get("response")),
                "Séjour": stay.fields.get("Arrivée") if stay else None,
            }
            yield NormalizedItem(
                item_type=REVIEW_RECEIVED_TYPE,
                category="Avis",
                timestamp=when,
                title=f"Avis de l'hôte — séjour du {stay.fields['Arrivée']}" if stay else "Avis d'un hôte",
                content=_text(review.get("comment")),
                author=HOST,
                context=stay.context if stay else None,
                fields=_clean(fields),
                raw=entry,
            )

    # -- search_history.json

    def _searches(self, searches: List[Dict]) -> Iterator[NormalizedItem]:
        for search in searches:
            when = parse_datetime(search.get("timeofsearch"))
            if when is None:
                continue
            city, country = _text(search.get("city")), _text(search.get("country"))
            destination = _text(search.get("rawlocation")) or ", ".join(p for p in (city, country) if p) or None
            checkin, checkout = parse_day(search.get("checkindate")), parse_day(search.get("checkoutdate"))
            nights = (checkout - checkin).days if checkin and checkout and checkout > checkin else None
            ahead = (checkin - when.date()).days if checkin and checkin >= when.date() else None
            code = country_code(country)
            fields = {
                "Destination": destination,
                CITY_FIELD: city,
                "Région": _text(search.get("state")),
                COUNTRY_FIELD: countries.name(code) if code else country,
                "Arrivée": _day_label(checkin),
                "Départ": _day_label(checkout),
                NIGHTS_FIELD: str(nights) if nights is not None else None,
                GUESTS_FIELD: _count(search.get("numberofguests")),
                "Recherché à l'avance": _days(ahead),
            }
            yield NormalizedItem(
                item_type=SEARCH_TYPE,
                category="Recherches",
                timestamp=when,
                title=destination or "Recherche sans destination",
                content=destination,
                author=destination,
                fields=_clean(fields),
                raw=search,
            )

    # -- wishlists.json

    def _wishlists(self, wishlists: List[Dict]) -> Iterator[NormalizedItem]:
        for wishlist in wishlists:
            name = _text(wishlist.get("name"))
            for entry in wishlist.get("wishlistItemData") or []:
                if not isinstance(entry, dict):
                    continue
                listing = _text(str(entry.get("pdpId") or "")) or None
                kind = _humanize(_word(entry.get("pdpType")), _PDP_TYPES) or "Logement"
                checkin, checkout = parse_day(entry.get("checkIn")), parse_day(entry.get("checkOut"))
                votes: Dict[str, int] = {}
                for vote in entry.get("wishlistItemVoteData") or []:
                    word = _VOTES.get((_word(vote.get("vote")) or "").upper()) if isinstance(vote, dict) else None
                    if word:
                        votes[word] = votes.get(word, 0) + 1
                notes = [_text(n.get("noteContent")) for n in entry.get("wishlistItemNoteData") or []
                         if isinstance(n, dict)]
                guests = sum(int(_number(entry.get(k)) or 0) for k in ("adults", "children", "infants"))
                yield NormalizedItem(
                    item_type=WISHLIST_TYPE,
                    category="Favoris",
                    timestamp=None,
                    title=f"{kind} {listing}" if listing else kind,
                    content=name,
                    author=name,
                    fields=_clean({
                        "Liste": name,
                        "Type": kind,
                        "Annonce": listing_url(listing) if kind == "Logement" else None,
                        "Arrivée": _day_label(checkin),
                        "Départ": _day_label(checkout),
                        GUESTS_FIELD: str(guests) if guests else None,
                        "Votes": ", ".join(f"{n} {word}" for word, n in votes.items()) or None,
                        "Note": "\n".join(n for n in notes if n) or None,
                    }),
                    raw=entry,
                )

    # -- messages.json: one conversation per thread

    @staticmethod
    def _owner(profile: Dict, reservations: List[Dict]) -> Optional[str]:
        if profile.get("id") is not None:
            return str(profile["id"])
        for reservation in reservations:
            guest = user_id(reservation.get("guestProfileUrl"))
            if guest:
                return guest
        return None

    @staticmethod
    def _message_text(content: Dict) -> Optional[str]:
        if not isinstance(content, dict):
            return None
        for key, inner in (("textContent", "body"), ("textAndReferenceContent", "text")):
            text = _text((content.get(key) or {}).get(inner)) if isinstance(content.get(key), dict) else None
            if text:
                return text
        prompt = content.get("multipleChoicePromptContent")
        if isinstance(prompt, dict):
            options = [_text(o.get("title")) for o in prompt.get("multipleChoiceOptions") or [] if isinstance(o, dict)]
            parts = [_text(prompt.get("promptText"))] + [f"• {o}" for o in options if o]
            return "\n".join(p for p in parts if p) or None
        answer = content.get("multipleChoiceResponseContent")
        if isinstance(answer, dict):
            return _text((answer.get("selectedMultipleChoiceOption") or {}).get("title"))
        return None

    def _messages(self, threads: List[Dict], owner: Optional[str], hosts: Dict[str, List[Dict]],
                  stays: Dict[str, NormalizedItem]) -> Iterator[NormalizedItem]:
        for thread in threads:
            entries = [e for e in thread.get("messagesAndContents") or [] if isinstance(e, dict)]
            if not entries:
                continue
            accounts = {str(p.get("accountId")) for p in thread.get("messageThreadParticipants") or []
                        if isinstance(p, dict) and p.get("accountId") is not None}
            moments = [parse_datetime((e.get("message") or {}).get("createdAt")) for e in entries]
            first = min((m for m in moments if m), default=None)
            # The reservation of the thread's host: the one made nearest the
            # thread's start (a host booked twice has one thread per stay).
            host, reservation = None, None
            for account in sorted(accounts - {owner}):
                for candidate in hosts.get(account, []):
                    booked = parse_datetime(candidate.get("createdAt"))
                    distance = abs((booked - first).total_seconds()) if booked and first else float("inf")
                    if reservation is None or distance < best:
                        host, reservation, best = account, candidate, distance
            stay = stays.get(_text(reservation.get("confirmationCode")) or "") if reservation else None
            if stay:
                label = f"Hôte — séjour du {stay.fields.get('Arrivée')}"
            elif accounts - {owner}:
                label = f"Conversation du {_day_label(first.date()) if first else '?'}"
            else:
                label = f"Assistance Airbnb — {_day_label(first.date()) if first else '?'}"
            for entry, when in zip(entries, moments):
                message = entry.get("message") or {}
                text = self._message_text(entry.get("messageContent") or {})
                if not text:
                    continue
                account = str(message.get("accountId")) if message.get("accountId") is not None else None
                if (_word(message.get("accountType")) or "").lower() == "service" or account is None:
                    author = AIRBNB
                elif account == owner:
                    author = ME
                elif account == host:
                    author = HOST
                else:
                    author = OTHER
                yield NormalizedItem(
                    item_type="message",
                    category="Messages",
                    timestamp=when,
                    content=text,
                    author=author,
                    context=label,
                    fields=_clean({"Réservation": stay.context if stay else None}),
                    raw={k: v for k, v in message.items() if k not in {"userAgent"}},
                )

    # -- airbnb_customer_support.json and profile_information.json

    def _support(self, emails: List[Dict]) -> Iterator[NormalizedItem]:
        for email in emails:
            subject, body = _text(email.get("subject")), _text(email.get("body"))
            if not subject and not body:
                continue
            yield NormalizedItem(
                item_type=SUPPORT_TYPE,
                category="Assistance",
                timestamp=parse_datetime(email.get("createdAt")),
                title=subject or "E-mail de l'assistance",
                content=body,
                author=AIRBNB,
                fields=_clean({"Objet": subject}),
                raw=email,
            )

    def _account(self, profile: Dict) -> Iterator[NormalizedItem]:
        """Only what names "Vous" as the owner of the conversations, and
        when the account was opened: nothing of the profile's identity."""
        if not profile:
            return
        created = parse_datetime(profile.get("createdAt"))
        yield NormalizedItem(
            item_type=ACCOUNT_TYPE,
            category="Compte",
            timestamp=created,
            title=ME,
            fields=_clean({
                "Membre depuis": _day_label(created.date()) if created else None,
                "Langue": _word(profile.get("preferredLocale")),
                "Devise": _word(profile.get("nativeCurrency")),
            }),
            raw=None,
        )


# ────────────────────────────────────────────────
# Anonymization (app/anonymize.py)
# ────────────────────────────────────────────────

# Keys holding a date or a moment in time.
_DATE_KEYS = {
    "createdat", "updatedat", "startdate", "enddate", "canceledat", "hostrespondeat", "hostfirstrespondedat",
    "submittedat", "firstsubmittedat", "firstcompletedat", "respondedat", "checkin", "checkout", "checkindate",
    "checkoutdate", "timeofsearch", "starttime", "endtime", "acceptedat", "verifiedat", "tosacceptedat",
    "birthdate",
}
# Airbnb's own vocabulary (statuses, codes, kinds, flags).
_ENUM_KEYS = {
    "status", "guestcurrency", "currency", "guestvatcountry", "ratingcategory", "tagtype", "categorytype",
    "revieweerole", "reviewerrole", "entitytype", "commentlanguage", "accounttype", "contenttype",
    "referencetype", "homeinquirystatus", "pdptype", "vote", "wishlisttype", "datepickertype", "activitytype",
    "eventtype", "processorresponsetext", "processorsettlementresponsetext", "source", "paymentnetwork",
    "processor", "gateway", "sourcetype", "tagname", "authorizationtype", "transactioninitiatedby",
    "preferredlocale", "nativecurrency", "market", "filetype", "liabilityshiftstatus",
}
# Places and names of things: replaced, but the same way throughout, so the
# searches still place the stays.
_LABEL_KEYS = {"city", "state", "rawlocation", "name", "paypalreceiptdescription"}
# Ids the importer joins on, whatever key holds them (a confirmation code is
# also a payment's `reservationId`, a host's id is in a profile URL).
_ID_KEYS = {
    "confirmationcode", "reservationid", "accountid", "reviewerid", "revieweeid", "entityid", "bookableid",
    "pdpid", "userid", "wishlistid", "wishlistitemid", "planid", "reviewid", "messagethreadid", "voteruserid",
    "creatoruserid", "owneruserid", "ownerid", "scheduleditemid", "planuserid", "profileid", "omnipageid",
}
_URL_KEYS = {"hostingurl", "hostprofileurl", "guestprofileurl", "listingownerprofileurl", "primaryguestprofileurl",
             "userprofileurl"}
_GPS_KEYS = {"searchlocationlatitude", "searchlocationlongitude", "latitude", "longitude", "lat", "lng"}
_AMOUNT_KEYS = {"amountmicros", "chargebackamountmicros"}
_URL_ID_RE = re.compile(r"(/(?:rooms|users/show)/)(\d+)")


def anonymization_kind(key: str) -> Optional[str]:
    """How app/anonymize.py treats one key of Airbnb's JSON, beyond its
    generic rule: "date", "enum" (kept when it has the shape of Airbnb's
    vocabulary), "label" (replaced consistently), "id" (replaced
    consistently, whatever key holds the same value), "url" (its id
    replaced the same way), "gps", "amount" (replaced the same way
    throughout), "country" (kept when it names a country) or None (the
    generic rule: names, contacts and free text replaced)."""
    name = key.strip().lower()
    if name in _DATE_KEYS:
        return "date"
    if name in _ENUM_KEYS:
        return "enum"
    if name in _LABEL_KEYS:
        return "label"
    if name in _ID_KEYS:
        return "id"
    if name in _URL_KEYS:
        return "url"
    if name in _GPS_KEYS:
        return "gps"
    if name in _AMOUNT_KEYS:
        return "amount"
    if name == "country":
        return "country"
    return None


def keeps_enum_value(value: str) -> bool:
    return bool(_WORD_RE.match(value.strip()))


def replace_url_ids(url: str, replace) -> str:
    """A listing's or a profile's URL with its id replaced (`replace(id)`)."""
    return _URL_ID_RE.sub(lambda m: m.group(1) + str(replace(m.group(2))), url)
