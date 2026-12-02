"""Booking.com's data export ("Mon compte › Paramètres de confidentialité ›
Demander vos données", booking.com/mysettings/privacy).

The archive is one `report.json` beside a few photos: the JSON is a dict of
Booking's internal services ("RESERVATION_SERVICE", "TRIPS_POWERHOUSE",
"SEARCH_V2"...), each a list of `{"topic": ..., "data": ...}` blocks -- or,
for a service with one topic, the block itself. `data` is a list of records,
or a dict of them keyed "0", "1"... where one key can hold a list of several.
The shapes below were read off a real export (12/2026), the oldest stays
years older than its trips.

What is read, and what is not:

| Service › topic | Becomes |
|---|---|
| `RESERVATION_SERVICE` › User reservations | `booking_stay` (a stay booked, its rooms -- one line each -- together; one cancelled, or not shown up at, says so under "Annulée") |
| `TRIPS_POWERHOUSE` › Trips | nothing of its own: a stay's country, city, address and cancellation terms |
| `REVIEWS` › Property reviews | `booking_review` |
| `REVIEWS` › Property photos | `booking_review_photo` (with its picture, from `REVIEWS/`) |
| `SEARCH_V2` › Search Logs | `booking_search` |
| `FLIGHTS` › Flights, Ancillaries | `booking_flight` (one per flight), `booking_flight_extra` (luggage...) |
| `CRBMS-GDPR-CONNECTOR` › Cars Bookings | `booking_car_rental` |
| `WISHLIST` › Wishlist | `booking_wishlist_item` |
| `TRIPS_PROMO_SERVICE` › Promotions offered | `booking_promotion` (undated) |

Left out on purpose: `USER_ACCOUNTS` (the account's identity, phone numbers,
address, avatar), `CS_TOOLING` (the same, as customer service sees it),
`WEB_MARKETING` (newsletter subscriptions, with their IP addresses), the
booker's name, e-mail, phone, address and IP address on every reservation,
a flight's passengers and the car renter's identity; and the services an
export holds empty (customer surveys, the assistant's chats).

Three points need a word of explanation:

* **No price.** Booking's export gives no amount for a stay, a flight or a
  rental: nothing here is a purchase, and nothing reaches the Achats tab.

* **Where a stay was.** A reservation names its property, not its place.
  The trips (`TRIPS_POWERHOUSE`, since 2017) give the property's country
  (an ISO code) and address, matched on the property's name and arrival
  date; the reviews give a city for the properties reviewed. A stay neither
  covers (older ones) has no country: it is counted, not placed.

* **A trip** is a run of stays one after the other (each arrival no more
  than a day after the previous departure): a week spent in three
  properties is one trip, named under the stay's "Voyage".

* **What a later export may change** stays out of what identifies a stay
  (app/dedup.py): a booking cancelled since the previous export keeps its
  type and only gains "Annulée", and the trip it belongs to and the city a
  later review gives it are fields, not its `context` or `content` -- so
  importing next year's export does not count a stay twice.
"""
import html
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from app import countries
from app.importers.base import BaseImporter, NormalizedItem
from app.importers.registry import register

STAY_TYPE = "booking_stay"
REVIEW_TYPE = "booking_review"
PHOTO_TYPE = "booking_review_photo"
SEARCH_TYPE = "booking_search"
FLIGHT_TYPE = "booking_flight"
FLIGHT_EXTRA_TYPE = "booking_flight_extra"
CAR_TYPE = "booking_car_rental"
WISHLIST_TYPE = "booking_wishlist_item"
PROMOTION_TYPE = "booking_promotion"

# The fields the travel views read (app/stats.py).
COUNTRY_FIELD = "Pays"
COUNTRY_CODE_FIELD = "Code pays"
CITY_FIELD = "Ville"
NIGHTS_FIELD = "Nuits"
GUESTS_FIELD = "Voyageurs"
ROOMS_FIELD = "Chambres"
LEAD_FIELD = "Réservé à l'avance"
PURPOSE_FIELD = "Motif"
CANCELED_FIELD = "Annulée"
TRIP_FIELD = "Voyage"

REPORT_NAME = "report.json"
# Services only Booking's report has. One is enough: an export can come
# with services left empty.
_KNOWN_SERVICES = {"RESERVATION_SERVICE", "TRIPS_POWERHOUSE", "SEARCH_V2", "CRBMS-GDPR-CONNECTOR", "WISHLIST"}

# Booking's vocabulary has this shape ("successful", "cancelled by guest",
# "TYPE_NON_REFUNDABLE", "mdot", "fr"): a replaced sentence ("Calme.") does not.
_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(?: [A-Za-z0-9_-]+){0,7}$")
# An accent written as UTF-8 and read back as Latin-1 ("à" -> "Ã\xa0"): the
# two characters of one such letter.
_MOJIBAKE_RE = re.compile("[\u00c2-\u00df][\u0080-\u00bf]")
_CANCELED_RE = re.compile(r"cancel|annul|no.?show", re.IGNORECASE)
_PURPOSES = {"leisure": "Loisirs", "business": "Affaires"}
_DEVICES = {
    "android": "Application Android", "ios": "Application iOS", "iphone": "Application iOS",
    "www": "Site web", "mdot": "Site mobile", "tdot": "Site tablette",
}
_SORTS = {
    "popularity": "Popularité", "price": "Prix", "genius": "Genius", "review_score_and_price": "Note et prix",
    "distance_from_search": "Distance", "class": "Étoiles", "bayesian_review_score": "Note",
}
_CABINS = {"ECONOMY": "Économique", "PREMIUM_ECONOMY": "Premium", "BUSINESS": "Affaires", "FIRST": "Première"}
_BENEFITS = {"DISCOUNT": "Réduction", "CASHBACK": "Remboursement", "CREDIT": "Crédit"}
_PRODUCTS = {"CAR": "Location de voiture", "HOTEL": "Hébergement", "ACCOMMODATION": "Hébergement",
             "FLIGHT": "Vol", "ATTRACTION": "Activité", "TAXI": "Taxi"}
_TERMS_RE = re.compile(r"^TYPE_FLEXIBLE_(\d+)_DAYS?$")
_TERMS = {
    "TYPE_NON_REFUNDABLE": "Non remboursable",
    "TYPE_FLEXIBLE_1_DAY_1_NIGHT": "Annulation gratuite jusqu'à la veille (1 nuit due ensuite)",
    "TYPE_FREE_6PM_ARRIVAL_DAY": "Annulation gratuite jusqu'à 18 h le jour d'arrivée",
}
# The booker's identity and the stay's guests: never kept, even in `raw`.
_IDENTITY_KEYS = re.compile(r"^(booker|stayer|guest name|passengers)", re.IGNORECASE)


# ────────────────────────────────────────────────
# Reading values
# ────────────────────────────────────────────────

def parse_datetime(value: Any) -> Optional[datetime]:
    """A Booking date: "2024-05-01", "2024-03-01 09:30:00",
    "2024-05-01T15:00:00+02:00" (kept at its local time), with fractional
    seconds or not. Anything else -- "0000-00-00" included -- is absent."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        return None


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


def _word(value: Any) -> Optional[str]:
    """Booking's vocabulary only: a value of the right shape, else absent."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and _WORD_RE.match(text) else None


def _repair(match: "re.Match") -> str:
    try:
        return match.group().encode("latin1").decode("utf8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return match.group()


def _text(value: Any) -> Optional[str]:
    """Free text as a person wrote it: Booking writes reviews HTML-escaped
    ("L&#39;accueil"), some with their accents mis-decoded ("Ã\\xa0"), and
    with Windows line ends."""
    if not isinstance(value, str):
        return None
    text = _MOJIBAKE_RE.sub(_repair, html.unescape(value))
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return text or None


def _place(value: Any) -> Optional[str]:
    """A city as Booking spells it, tidied: "New York (New York)" -> "New
    York", "golfo aranci" -> "Golfo Aranci"."""
    text = _text(value)
    if not text:
        return None
    text = re.sub(r"\s*\([^)]*\)$", "", text).strip()
    if text.islower() or text.isupper():
        text = text.title()
    return text if len(text) > 1 else None


def _day_label(value: Optional[date]) -> Optional[str]:
    return value.strftime("%d/%m/%Y") if value else None


def _days(value: Optional[int], unit: str = "jour") -> Optional[str]:
    if value is None:
        return None
    return f"{value} {unit}{'s' if abs(value) > 1 else ''}"


def _clean(fields: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in fields.items() if v not in (None, "")}


def _humanize(word: Optional[str], labels: Dict[str, str]) -> Optional[str]:
    if not word:
        return None
    return labels.get(word) or labels.get(word.lower()) or labels.get(word.upper()) \
        or word.replace("_", " ").capitalize()


def stay_state(reservation: Dict) -> Tuple[bool, Optional[str]]:
    """(cancelled, the status shown). Booking's states: "successful",
    "cancelled by guest", "no show waived fees"...; one is written
    "cancelled by bosuccessfulings invalid payment" (sic). An unknown state
    (an anonymized copy) leaves the "Cancelled at" date to tell."""
    state = _word(reservation.get("Reservation state"))
    canceled = bool(state and _CANCELED_RE.search(state)) or bool(parse_datetime(reservation.get("Cancelled at")))
    if state is None:
        return canceled, "Annulée" if canceled else None
    lower = state.lower()
    if "no show" in lower:
        label = "Non présenté"
    elif "invalid payment" in lower:
        label = "Annulée (paiement refusé)"
    elif "cancel" in lower and "guest" in lower:
        label = "Annulée par vous"
    elif canceled:
        label = "Annulée"
    elif lower == "successful":
        label = "Confirmée"
    else:
        label = state.capitalize()
    if canceled and "waived fees" in lower:
        label += ", sans frais"
    return canceled, label


def terms_label(term_type: Optional[str]) -> Optional[str]:
    """A stay's cancellation terms, from its payment term's type."""
    word = _word(term_type)
    if not word or word == "TYPE_UNKNOWN":
        return None
    if word in _TERMS:
        return _TERMS[word]
    match = _TERMS_RE.match(word)
    if match:
        days = int(match.group(1))
        return f"Annulation gratuite jusqu'à {_days(days)} avant"
    return word.removeprefix("TYPE_").replace("_", " ").capitalize()


def country_code(value: Any) -> Optional[str]:
    word = _word(value)
    return word.lower() if word and len(word) == 2 and word.isalpha() else None


# ────────────────────────────────────────────────
# The report's layout
# ────────────────────────────────────────────────

def _blocks(report: Dict, service: str) -> List[Dict]:
    value = report.get(service)
    if isinstance(value, dict):
        return [value]
    return [b for b in value if isinstance(b, dict)] if isinstance(value, list) else []


def topic(report: Dict, service: str, name: Optional[str] = None) -> Any:
    """The `data` of one topic of one service (the first, with no name)."""
    for block in _blocks(report, service):
        if name is None or str(block.get("topic", "")).strip().lower() == name.lower():
            return block.get("data")
    return None


def records(data: Any) -> Iterator[Dict]:
    """Every record of a topic's `data`: a list of them, or a dict keyed
    "0", "1"... where a key can hold one record or a list of several."""
    if isinstance(data, dict):
        values: Iterable = data.values()
    elif isinstance(data, list):
        values = data
    else:
        return
    for value in values:
        if isinstance(value, dict):
            yield value
        elif isinstance(value, list):
            yield from (v for v in value if isinstance(v, dict))


def find_report(root: Path) -> Optional[Path]:
    direct = root / REPORT_NAME
    if direct.is_file():
        return direct
    for depth in ("*", "*/*"):
        for path in sorted(root.glob(f"{depth}/{REPORT_NAME}")):
            return path
    return None


def _key(name: Any) -> str:
    return (name if isinstance(name, str) else "").strip().casefold()


ROOMS_KEY = "Number of rooms"  # set by _merge_room, not Booking's


def _merge_room(stay: Dict, line: Dict) -> None:
    """Fold another room's line of a stay into the stay: its guests add up,
    the stay lasts until the last room is left, and every room is named."""
    stay[ROOMS_KEY] = stay.get(ROOMS_KEY, 1) + 1
    guests = [g for g in (_number(stay.get("Number of guests")), _number(line.get("Number of guests"))) if g]
    if guests:
        stay["Number of guests"] = int(sum(guests))
    nights = [n for n in (_number(stay.get("Number of nights")), _number(line.get("Number of nights")))
              if n is not None]
    if nights:
        stay["Number of nights"] = int(max(nights))
    checkouts = [d for d in (parse_day(stay.get("Checkout date")), parse_day(line.get("Checkout date"))) if d]
    if checkouts:
        stay["Checkout date"] = max(checkouts).isoformat()
    rooms = [r for r in str(stay.get("Room name") or "").split(" ; ") if r]
    room = _text(line.get("Room name"))
    if room and room not in rooms:
        stay["Room name"] = " ; ".join(rooms + [room])


# ────────────────────────────────────────────────
# The importer
# ────────────────────────────────────────────────

@register
class BookingImporter(BaseImporter):
    key = "booking"
    label = "Booking.com"
    type_labels = {
        STAY_TYPE: "Séjour",
        REVIEW_TYPE: "Avis",
        PHOTO_TYPE: "Photo d'avis",
        SEARCH_TYPE: "Recherche",
        FLIGHT_TYPE: "Vol",
        FLIGHT_EXTRA_TYPE: "Option de vol",
        CAR_TYPE: "Location de voiture",
        WISHLIST_TYPE: "Favori",
        PROMOTION_TYPE: "Promotion",
    }

    def detect(self, root: Path) -> bool:
        report = find_report(root)
        if report is None:
            return False
        try:
            data = json.loads(report.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and bool(_KNOWN_SERVICES & set(data))

    def parse(self, root: Path) -> Iterator[NormalizedItem]:
        path = find_report(root)
        if path is None:
            return
        report = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(report, dict):
            return
        base = path.parent
        reviews = list(records(topic(report, "REVIEWS", "Property reviews")))
        cities = {_key(r.get("hotel_name")): _place(r.get("hotel_city")) for r in reviews if r.get("hotel_name")}
        stays = list(self._stays(report, cities))
        yield from stays
        for parse in (
            lambda: self._reviews(reviews, stays),
            lambda: self._photos(report, root, base),
            lambda: self._searches(report),
            lambda: self._flights(report),
            lambda: self._cars(report),
            lambda: self._wishlist(report),
            lambda: self._promotions(report),
        ):
            try:
                yield from parse()
            except Exception:
                continue

    # -- RESERVATION_SERVICE (what was booked) joined to TRIPS_POWERHOUSE
    # (where it was): one stay per reservation.

    @staticmethod
    def _trip_reservations(report: Dict) -> Dict[Tuple[str, Optional[date]], Dict]:
        """(property name, arrival day) -> the trip's view of that stay."""
        index: Dict[Tuple[str, Optional[date]], Dict] = {}
        for trip in records(topic(report, "TRIPS_POWERHOUSE", "Trips")):
            for reservation in trip.get("reservations") or []:
                hotel = reservation.get("hotel") if isinstance(reservation, dict) else None
                if not isinstance(hotel, dict):
                    continue
                index.setdefault((_key(hotel.get("name")), parse_day(reservation.get("start"))), reservation)
        return index

    def _stays(self, report: Dict, cities: Dict[str, Optional[str]]) -> Iterator[NormalizedItem]:
        trips = self._trip_reservations(report)
        # Booking writes a reservation once per room ("Number of guests" the
        # room's): the lines of one stay -- same property, same arrival, same
        # state -- are one stay, or its stays and nights would count once a
        # room. A room can be left earlier than the others (one stays 4
        # nights, two 2): the stay lasts as long as the longest.
        stays: Dict[Tuple, Dict] = {}
        for reservation in records(topic(report, "RESERVATION_SERVICE")):
            if "Hotel name" not in reservation and "Checkin date" not in reservation:
                continue  # the flight booking: its flights are read from FLIGHTS
            checkin = parse_day(reservation.get("Checkin date"))
            if checkin is None:
                continue
            canceled, _status = stay_state(reservation)
            same = (_key(reservation.get("Hotel name")), checkin, canceled)
            if same in stays:
                _merge_room(stays[same], reservation)
            else:
                stays[same] = dict(reservation)
        rows = []
        for (_name, checkin, _canceled), reservation in stays.items():
            canceled, status = stay_state(reservation)
            rows.append((checkin, parse_day(reservation.get("Checkout date")), canceled, status, reservation))
        rows.sort(key=lambda r: (r[0], r[1] or r[0]))

        # Trips: runs of stays one after the other (see the module docstring).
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
                yield self._stay(reservation, checkin, checkout, canceled, status, trips, cities, trip_of.get(index))
            except Exception:
                continue

    def _stay(self, reservation: Dict, checkin: date, checkout: Optional[date], canceled: bool,
              status: Optional[str], trips: Dict, cities: Dict, trip: Optional[Tuple[date, date]]) -> NormalizedItem:
        name = _text(reservation.get("Hotel name"))
        match = trips.get((_key(name), checkin)) or {}
        hotel = match.get("hotel") or {}
        location = hotel.get("location") or {}
        code = country_code(location.get("cc1"))
        address = location.get("address") or {}
        city = _place(location.get("city")) or cities.get(_key(name))
        terms = None
        for component in match.get("components") or []:
            terms = terms or terms_label((component.get("payment_term") or {}).get("type"))

        nights = _number(reservation.get("Number of nights"))
        if nights is None and checkout:
            nights = (checkout - checkin).days
        guests = _number(reservation.get("Number of guests"))
        rooms = _number(reservation.get(ROOMS_KEY)) or 1
        created = parse_datetime(reservation.get("Created"))
        lead = (checkin - created.date()).days if created and created.date() <= checkin else None
        country = countries.name(code) if code else None
        fields = {
            "Établissement": name,
            COUNTRY_FIELD: country,
            COUNTRY_CODE_FIELD: code.upper() if code else None,
            CITY_FIELD: city,
            "Adresse": _text(address.get("value")) if isinstance(address, dict) else None,
            "Arrivée": _day_label(checkin),
            "Départ": _day_label(checkout),
            NIGHTS_FIELD: str(int(nights)) if nights is not None and nights >= 0 else None,
            GUESTS_FIELD: str(int(guests)) if guests and guests > 0 else None,
            # Only past one room: a stay of one keeps the fields it had before
            # rooms were counted, so importing again does not count it twice.
            ROOMS_FIELD: str(int(rooms)) if rooms > 1 else None,
            "Chambre": _text(reservation.get("Room name")),
            PURPOSE_FIELD: _humanize(_word(reservation.get("Travel purpose")), _PURPOSES),
            "Statut": status,
            "Réservé le": created.strftime("%d/%m/%Y %H:%M") if created else None,
            LEAD_FIELD: _days(lead),
            CANCELED_FIELD: "Oui" if canceled else None,
            "Annulé le": _day_label(parse_day(reservation.get("Cancelled at"))),
            "Conditions d'annulation": terms,
            TRIP_FIELD: f"du {_day_label(trip[0])} au {_day_label(trip[1])}" if trip else None,
            "Message à l'établissement": _text(reservation.get("Hotel reservation guest comments")),
            "Demande spéciale": _text(reservation.get("Room reservation guest comments")),
        }
        title = name or "Séjour"
        return NormalizedItem(
            item_type=STAY_TYPE,
            category="Séjours",
            timestamp=datetime.combine(checkin, datetime.min.time()),
            title=title,
            content=country,
            author=country,
            fields=_clean(fields),
            raw={k: v for k, v in reservation.items() if not _IDENTITY_KEYS.match(k)},
        )

    # -- REVIEWS

    def _reviews(self, reviews: List[Dict], stays: List[NormalizedItem]) -> Iterator[NormalizedItem]:
        by_hotel: Dict[str, List[NormalizedItem]] = {}
        for stay in stays:
            if not stay.fields.get(CANCELED_FIELD):
                by_hotel.setdefault(_key(stay.title), []).append(stay)
        for review in reviews:
            hotel = _text(review.get("hotel_name"))
            when = parse_datetime(review.get("completed"))
            positive, negative = _text(review.get("hotel_positive")), _text(review.get("hotel_negative"))
            tips, heading = _text(review.get("tips")), _text(review.get("title"))
            # The stay reviewed: the last one there before the review.
            stay = None
            for candidate in sorted(by_hotel.get(_key(hotel), []), key=lambda s: s.timestamp):
                if when is None or candidate.timestamp <= when:
                    stay = candidate
            parts = [f"+ {positive}" if positive else None, f"− {negative}" if negative else None,
                     f"Conseil : {tips}" if tips else None]
            fields = {
                "Établissement": hotel,
                CITY_FIELD: _place(review.get("hotel_city")),
                COUNTRY_FIELD: stay.fields.get(COUNTRY_FIELD) if stay else None,
                "Titre": heading,
                "Points positifs": positive,
                "Points négatifs": negative,
                "Conseil": tips,
                "Séjour": stay.fields.get("Arrivée") if stay else None,
            }
            yield NormalizedItem(
                item_type=REVIEW_TYPE,
                category="Avis",
                timestamp=when,
                title=heading or hotel or "Avis",
                content="\n".join(p for p in parts if p) or None,
                author=hotel,
                fields=_clean(fields),
                raw=review,
            )

    def _photos(self, report: Dict, root: Path, base: Path) -> Iterator[NormalizedItem]:
        for photo in records(topic(report, "REVIEWS", "Property photos")):
            meta = photo.get("meta_data") or {}
            filename = meta.get("filename") if isinstance(meta, dict) else None
            if not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename:
                continue
            path = base / "REVIEWS" / filename
            media = [(path.relative_to(root).as_posix(), "photo")] if path.is_file() else []
            yield NormalizedItem(
                item_type=PHOTO_TYPE,
                category="Avis",
                timestamp=parse_datetime(photo.get("created")),
                title="Photo d'avis",
                media=media,
                fields=_clean({"Fichier": filename}),
                raw=photo,
            )

    # -- SEARCH_V2

    def _searches(self, report: Dict) -> Iterator[NormalizedItem]:
        for search in records(topic(report, "SEARCH_V2", "Search Logs")):
            day = parse_day(search.get("date"))
            if day is None:
                continue
            destination = _text(search.get("destination"))
            checkin, checkout = parse_day(search.get("checkin")), parse_day(search.get("checkout"))
            nights = (checkout - checkin).days if checkin and checkout and checkout > checkin else None
            ahead = (checkin - day).days if checkin and checkin >= day else None
            adults, children, rooms = (_number(search.get(k)) for k in ("adults", "children", "rooms"))
            device = _word(search.get("site_type"))
            fields = {
                "Destination": destination,
                "Arrivée": _day_label(checkin),
                "Départ": _day_label(checkout),
                NIGHTS_FIELD: str(nights) if nights is not None else None,
                "Adultes": str(int(adults)) if adults else None,
                "Enfants": str(int(children)) if children else None,
                "Chambres": str(int(rooms)) if rooms else None,
                "Appareil": _humanize(device.lower() if device else None, _DEVICES),
                "Tri": _humanize(_word(search.get("rank_order")), _SORTS),
                "Recherché à l'avance": _days(ahead),
            }
            yield NormalizedItem(
                item_type=SEARCH_TYPE,
                category="Recherches",
                timestamp=datetime.combine(day, datetime.min.time()),
                title=destination or "Recherche sans destination",
                content=destination,
                author=destination,
                fields=_clean(fields),
                raw=search,
            )

    # -- FLIGHTS

    def _flights(self, report: Dict) -> Iterator[NormalizedItem]:
        for flight in records(topic(report, "FLIGHTS", "Flights")):
            departs = parse_datetime(flight.get("Departure Date and Time"))
            arrives = parse_datetime(flight.get("Arrival Date and Time"))
            origin, destination = _word(flight.get("Departure Airport")), _word(flight.get("Arrival Airport"))
            number = _text(flight.get("Flight Number"))
            airline = number.split()[0] if number and " " in number else None
            fields = {
                "Vol": number,
                "Compagnie": airline,
                "Départ": origin,
                "Arrivée": destination,
                "Départ le": departs.strftime("%d/%m/%Y %H:%M") if departs else None,
                "Arrivée le": arrives.strftime("%d/%m/%Y %H:%M") if arrives else None,
                "Durée": f"{int((arrives - departs).total_seconds() // 60)} min"
                if departs and arrives and arrives > departs else None,
                "Classe": _humanize(_word(flight.get("Cabin Class")), _CABINS),
            }
            yield NormalizedItem(
                item_type=FLIGHT_TYPE,
                category="Vols",
                timestamp=departs,
                title=f"{origin} → {destination}" if origin and destination else number or "Vol",
                content=number,
                author=airline,
                fields=_clean(fields),
                raw=flight,
            )
        for extra in records(topic(report, "FLIGHTS", "Ancillaries")):
            product = _text(extra.get("Product"))
            if not product:
                continue
            yield NormalizedItem(
                item_type=FLIGHT_EXTRA_TYPE,
                category="Vols",
                timestamp=parse_datetime(extra.get("Purchase Date")),
                title=product,
                fields=_clean({"Option": product}),
                raw=extra,
            )

    # -- CRBMS-GDPR-CONNECTOR: car rentals. Only the rental: the renter's
    # name, age, phone, e-mail and address stay out.

    def _cars(self, report: Dict) -> Iterator[NormalizedItem]:
        for rental in records(topic(report, "CRBMS-GDPR-CONNECTOR", "Cars Bookings")):
            pickup, dropoff = parse_datetime(rental.get("pick up time")), parse_datetime(rental.get("drop off time"))
            where, back = _text(rental.get("pick up location")), _text(rental.get("drop off location"))
            booked = parse_datetime(rental.get("book date"))
            days = None
            if pickup and dropoff and dropoff > pickup:
                days = max(1, -(-int((dropoff - pickup).total_seconds()) // 86400))
            fields = {
                "Prise en charge": where,
                "Restitution": back if back != where else None,
                "Du": pickup.strftime("%d/%m/%Y %H:%M") if pickup else None,
                "Au": dropoff.strftime("%d/%m/%Y %H:%M") if dropoff else None,
                "Durée": _days(days),
                "Réservé le": booked.strftime("%d/%m/%Y %H:%M") if booked else None,
                "Vol d'arrivée": _text(rental.get("flight number")),
                "Devis": "Oui" if rental.get("quote") is True else None,
            }
            yield NormalizedItem(
                item_type=CAR_TYPE,
                category="Locations de voiture",
                timestamp=pickup or booked,
                title=f"Location de voiture — {where}" if where else "Location de voiture",
                content=where,
                author=where,
                fields=_clean(fields),
                raw={k: v for k, v in rental.items() if k in {
                    "version", "quote", "first date", "book date", "country", "language", "flight number",
                    "airline", "pick up location", "pick up time", "drop off location", "drop off time"}},
            )

    # -- WISHLIST and TRIPS_PROMO_SERVICE

    def _wishlist(self, report: Dict) -> Iterator[NormalizedItem]:
        kinds = (("hotels", "hotel_name", "Hébergement"), ("attractions", "name", "Activité"),
                 ("flights", "name", "Vol"))
        for wishlist in records(topic(report, "WISHLIST", "Wishlist")):
            list_name = _text(wishlist.get("name"))
            for key, name_key, kind in kinds:
                for entry in wishlist.get(key) or []:
                    if not isinstance(entry, dict):
                        continue
                    name = _text(entry.get(name_key) or entry.get("name") or entry.get("title"))
                    if not name:
                        continue
                    yield NormalizedItem(
                        item_type=WISHLIST_TYPE,
                        category="Favoris",
                        timestamp=parse_datetime(entry.get("created")) or parse_datetime(wishlist.get("last_change")),
                        title=name,
                        content=list_name,
                        author=list_name,
                        fields=_clean({"Liste": list_name, "Type": kind}),
                        raw=entry,
                    )

    def _promotions(self, report: Dict) -> Iterator[NormalizedItem]:
        for promotion in records(topic(report, "TRIPS_PROMO_SERVICE", "Promotions offered")):
            description = _text(promotion.get("Description"))
            if not description:
                continue
            yield NormalizedItem(
                item_type=PROMOTION_TYPE,
                category="Promotions",
                timestamp=None,
                title=description,
                fields=_clean({
                    "Avantage": _humanize(_word(promotion.get("Benefit")), _BENEFITS),
                    "Sur": _humanize(_word(promotion.get("OnProduct")), _PRODUCTS),
                }),
                raw=promotion,
            )


# ────────────────────────────────────────────────
# Anonymization (app/anonymize.py)
# ────────────────────────────────────────────────

# Keys holding a date or a moment in time, in every shape Booking writes them.
_DATE_KEYS = {
    "checkin date", "checkout date", "created", "cancelled at", "completed", "last_change", "start", "end",
    "from", "until", "date", "checkin", "checkout", "purchase date", "date last updated", "book date",
    "first date", "pick up time", "drop off time", "reservation date", "creationdate", "booking date",
    "cancellation date", "departure date and time", "arrival date and time", "start_time", "end_time",
}
# Booking's own vocabulary (statuses, codes, devices, flags).
_ENUM_KEYS = {
    "reservation state", "travel purpose", "smoking preferences", "cc1", "reservation_type", "type",
    "cabin class", "booking status", "site_type", "language", "visitor_country", "rank_order", "benefit",
    "onproduct", "approved", "suppressed", "booker country code", "booker language", "booker country",
    "point of sale", "client type", "payment status", "version", "gender", "is genius", "country code",
    "currency code", "topic",
}
# Places and names of things: replaced, but the same way throughout, so the
# reservations still meet their trips and the reviews their stays.
_LABEL_KEYS = {
    "hotel name", "hotel_name", "hotel_city", "destination", "name", "city", "pick up location",
    "drop off location", "room name", "value", "flight number", "departure airport", "arrival airport",
    "description", "product",
}
# A photo's file name: the anonymized copy keeps its files' names (and puts a
# placeholder picture in them), so the name must stay to still find its file.
_KEEP_KEYS = {"filename"}


def anonymization_kind(key: str) -> Optional[str]:
    """How app/anonymize.py treats one key of Booking's report, beyond its
    generic JSON rule: "date" (shifted like any timestamp), "enum" (kept when
    it has the shape of Booking's vocabulary), "label" (replaced
    consistently), "keep" or None (the generic rule: names, contacts and free text
    replaced)."""
    name = key.strip().lower()
    if name in _KEEP_KEYS:
        return "keep"
    if name in _DATE_KEYS:
        return "date"
    if name in _ENUM_KEYS:
        return "enum"
    if name in _LABEL_KEYS:
        return "label"
    return None


def keeps_enum_value(value: str) -> bool:
    return bool(_WORD_RE.match(value.strip()))
