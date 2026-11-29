"""Uber's data export ("Confidentialité › Centre de confidentialité ›
Télécharger vos données", myprivacy.uber.com).

The archive is one `Uber Data/` folder holding a `readme.html` and plain CSVs
with a header row, grouped by theme (`Rider/`, `Eats/`, `Account and
Profile/`); a file too long for one CSV is split into `name-0.csv`,
`name-1.csv`... The column names below were read off a real export (11/2026,
9 files, rides since 2016 and Uber Eats orders since 2017). Its anonymized copy
kept the dates and the numbers' shapes, not Uber's own words (statuses,
currencies, products), so every parser here reads a value it does not know as
absent, never as "completed" or 0.

What is read, and what is not:

| File | Becomes |
|---|---|
| `Rider/rider_lifetime_trips-*.csv` | `uber_trip` (a ride taken: the Courses and Achats tabs) / `uber_cancellation_fee` (a ride cancelled for a fee: Achats) / `uber_trip_canceled` (the rest) |
| `Eats/eats_order_details-*.csv` | `uber_eats_order` (one per order: Achats) / `uber_eats_canceled` (an order that didn't go through) and `uber_eats_item` (each dish or article in it) |
| `Account and Profile/customer_support_tickets-*.csv` | `uber_support_message` |

Left out on purpose: `Rider/rider_app_analytics-*.csv` (every app event, with
its GPS position, IP address, IMEI and serial number), `Account and
Profile/rider_account_profile_information-*.csv` (the account holder's own
identity), `payment_methods-*.csv`, `rider_eater_saved_locations.csv` (home
and work addresses), `communications_from_uber-*.csv` (Uber's own e-mails and
push notifications), `Rider/rider_lifetime_ratings_received-*.csv` (the
ratings drivers gave, with no date or ride to tie them to) and the readme.

Three points need a word of explanation:

* **A ride is a purchase.** Its fare (`original_fare_local`, else the upfront
  price shown when it was ordered) plus the tip is its amount, so it counts in
  the Achats tab, grouped by the product it was ("UberX", "Green"...). A ride
  cancelled with a fee counts for that fee alone. A ride the export gives no
  fare for (some older ones only keep the tip) has no amount: a tip alone is
  not what the ride cost.

* **One currency for the whole history.** A ride is priced in the currency
  of the city it was taken in, an order in the restaurant's: a history spans
  euros, dollars, pounds, yen, forints... added up as they are, 2,733 yen
  would weigh as much as 2,733 euros. Uber also writes each price in dollars
  at that day's rate (`original_fare_usd`, `Sku_Price_Usd`), so every amount
  is brought to the export's main currency (the one most rides and orders
  are in) with the export's own rates and nothing else: the local price over
  its dollar price gives the row's rate, and the main currency's rows give
  the main currency's rate to the dollar over time (the nearest one is used).
  `Montant` is then in the main currency, and `Montant d'origine` keeps what
  was charged where. An amount with no rate to go by is left without a
  `Montant` rather than added as it stands.

* **Whether a ride happened.** `is_completed`, then `status`, say so; when
  neither reads as Uber's vocabulary (an anonymized copy), a ride with a
  drop-off time is a ride taken.

* **An Uber Eats order spans one row per article.** Every row repeats the
  order's id, restaurant and total (`Order_Price`): the order is one
  `uber_eats_order` carrying that total (delivery and fees included), and each
  row its own `uber_eats_item` -- summing the articles would miss the fees, and
  summing the rows would count the total once per article.

Distances are in miles in the export, and shown in kilometres.
"""
import csv
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from app.importers.base import BaseImporter, NormalizedItem
from app.importers.registry import register

TRIP_TYPE = "uber_trip"
CANCELLATION_FEE_TYPE = "uber_cancellation_fee"
CANCELED_TRIP_TYPE = "uber_trip_canceled"
EATS_ORDER_TYPE = "uber_eats_order"
EATS_CANCELED_TYPE = "uber_eats_canceled"
EATS_ITEM_TYPE = "uber_eats_item"
SUPPORT_TYPE = "uber_support_message"

# The category a ride's or an order's purchase falls under in the Achats tab
# (stats.purchase_category reads this field).
SERVICE_FIELD = "Service"
EATS_SERVICE = "Uber Eats"
CANCELLATION_SERVICE = "Frais d'annulation"

KM_PER_MILE = 1.609344

# A file of the export: its name without the "-0" part a split file gets.
_FILE_RE = re.compile(r"^(?P<name>[a-z_]+?)(?:-\d+)?\.csv$", re.IGNORECASE)
# Names only Uber's export uses. One is enough to recognize it: the request
# page lets you pick what to download.
_KNOWN_NAMES = {
    "rider_lifetime_trips", "eats_order_details", "rider_app_analytics", "rider_account_profile_information",
    "rider_lifetime_ratings_received", "rider_eater_saved_locations", "communications_from_uber",
}

_TRUE = {"true", "t", "1", "yes", "y", "oui"}
_FALSE = {"false", "f", "0", "no", "n", "non"}
_CANCELED_RE = re.compile(r"cancel|annul|unfulfill|fail|declin|refus|expired|no_?driver", re.IGNORECASE)
_COMPLETED_RE = re.compile(r"complet|finish|deliver|termin", re.IGNORECASE)
_TRIP_STATUS_LABELS = {
    "COMPLETED": "Terminée", "RIDER_CANCELED": "Annulée par vous", "RIDER_CANCELLED": "Annulée par vous",
    "DRIVER_CANCELED": "Annulée par le chauffeur", "DRIVER_CANCELLED": "Annulée par le chauffeur",
    "CANCELED": "Annulée", "CANCELLED": "Annulée", "UNFULFILLED": "Sans chauffeur", "FAILED": "Échouée",
}
_ORDER_STATUS_LABELS = {
    "COMPLETED": "Livrée", "DELIVERED": "Livrée", "CANCELED": "Annulée", "CANCELLED": "Annulée",
    "FAILED": "Échouée", "UNFULFILLED": "Non honorée", "REFUNDED": "Remboursée",
}
_FULFILLMENT_LABELS = {
    "DELIVERY": "Livraison", "DELIVERY_THIRD_PARTY": "Livraison", "PICKUP": "À emporter",
    "DINE_IN": "Sur place",
}
# Uber's vocabulary has this shape ("COMPLETED", "rider_canceled", "UberX",
# "Comfort Electric"): a replaced sentence ("Calme.") does not.
_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?: [A-Za-z0-9_]+){0,3}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

Row = Dict[str, str]

# A ride's (local, dollar) price pairs, most telling first: the first one
# with both set gives the rate the ride was priced at.
_TRIP_USD_PAIRS = (
    "original_fare", "client_upfront_fare", "base_fare", "booking_fee", "per_mile_fare", "per_minute_fare",
    "surge_fare", "service_fee", "toll_amount", "cancellation_fee", "minimum_fare_roundup", "wait_time_fare",
)

# How Uber spells a product across the years ("uberX", "UberX", "GREEN"):
# one name each.
_PRODUCT_NAMES = {
    "uberx": "UberX", "uberxl": "UberXL", "uberx saver": "UberX Saver", "uberblack": "Uber Black",
    "black": "Black", "black van": "Black Van", "green": "Green", "comfort": "Comfort", "uberpool": "UberPool",
    "pool": "Pool", "van": "Van", "taxi": "Taxi", "berline": "Berline",
}


def _get(row: Row, *names: str) -> Optional[str]:
    for name in names:
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def parse_date(value: Any) -> Optional[datetime]:
    """An Uber date: "2016-10-25 20:40:27 +0000 UTC" (the UTC columns),
    "2016-10-25 20:40:27" or with a "T" (the local ones), with fractional
    seconds or not. Anything else is absent."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = re.sub(r"\s+UTC$", "", value.strip())
    text = re.sub(r"\s+([+-]\d{2}):?(\d{2})$", r"\1:\2", text).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        return None


def parse_number(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return float(value.strip().replace(",", "."))
    except ValueError:
        return None


def parse_bool(value: Any) -> Optional[bool]:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return True if text in _TRUE else False if text in _FALSE else None


def _word(value: Optional[str]) -> Optional[str]:
    """Uber's vocabulary only: a value of the right shape, else absent."""
    return value if value and _WORD_RE.match(value) else None


def _currency(value: Optional[str]) -> Optional[str]:
    return value.upper() if value and _CURRENCY_RE.match(value.upper()) and value.isalpha() else None


def _money(value: Optional[float], currency: Optional[str]) -> Optional[str]:
    """Stored the way every other amount in the app is ("9.99 EUR")."""
    if value is None:
        return None
    return f"{value:.2f} {currency}" if currency else f"{value:.2f}"


def _yes(value: Any) -> Optional[str]:
    return "Oui" if parse_bool(value) else None


def _label(value: Optional[str], labels: Dict[str, str]) -> Optional[str]:
    word = _word(value)
    if not word:
        return None
    return labels.get(word.upper(), word.replace("_", " ").capitalize())


def product_name(value: Optional[str]) -> Optional[str]:
    """Uber's product, spelled one way: "uberX" and "UberX" are one product."""
    word = _word(value)
    if not word:
        return None
    known = _PRODUCT_NAMES.get(word.casefold())
    if known:
        return known
    return word.title() if word.isupper() or word.islower() else word


def _rate(pairs: Iterable[Tuple[Optional[float], Optional[float]]]) -> Optional[float]:
    """Local units per dollar, from (local, dollar) prices of one row."""
    for local, usd in pairs:
        if local and usd and local > 0 and usd > 0:
            return local / usd
    return None


def trip_rate(row: Row) -> Optional[float]:
    return _rate((parse_number(row.get(f"{name}_local")), parse_number(row.get(f"{name}_usd")))
                 for name in _TRIP_USD_PAIRS)


def order_rate(lines: List[Row]) -> Optional[float]:
    local = sum(parse_number(line.get("Sku_Price_Local")) or 0.0 for line in lines
                if (parse_number(line.get("Sku_Price_Usd")) or 0) > 0)
    usd = sum(parse_number(line.get("Sku_Price_Usd")) or 0.0 for line in lines
              if (parse_number(line.get("Sku_Price_Local")) or 0) > 0)
    return _rate([(local, usd)])


class Converter:
    """Brings an amount to the export's main currency, with the export's own
    rates (see the module docstring). `observations`: (when, currency,
    local units per dollar) of every row priced in both."""

    def __init__(self, observations: Iterable[Tuple[Optional[datetime], Optional[str], Optional[float]]]):
        observations = [o for o in observations if o[1]]
        counts: Dict[str, int] = {}
        for _when, currency, _rate_ in observations:
            counts[currency] = counts.get(currency, 0) + 1
        self.main = max(counts, key=lambda c: (counts[c], c)) if counts else None
        self._main_rates = sorted((when, rate) for when, currency, rate in observations
                                  if currency == self.main and when and rate)

    def _main_rate(self, when: Optional[datetime]) -> Optional[float]:
        if not self._main_rates:
            return None
        if when is None:
            return self._main_rates[len(self._main_rates) // 2][1]
        return min(self._main_rates, key=lambda entry: abs((entry[0] - when).total_seconds()))[1]

    def convert(self, amount: Optional[float], currency: Optional[str], when: Optional[datetime],
                rate: Optional[float]) -> Optional[float]:
        """`amount` in the main currency; None when it cannot be told."""
        if amount is None:
            return None
        if currency is None or currency == self.main or self.main is None:
            return amount if currency == self.main or self.main is None else None
        main_rate = self._main_rate(when)
        if not rate or not main_rate:
            return None
        return amount / rate * main_rate


def trip_happened(row: Row) -> bool:
    """Whether a row of rider_lifetime_trips is a ride taken (see the module
    docstring)."""
    completed = parse_bool(row.get("is_completed"))
    if completed is not None:
        return completed
    status = _word(_get(row, "status"))
    if status:
        if _CANCELED_RE.search(status):
            return False
        if _COMPLETED_RE.search(status):
            return True
    return bool(_get(row, "dropoff_timestamp_local", "dropoff_timestamp_utc"))


def _trip_currency(row: Row) -> Optional[str]:
    # Some older rides leave currency_code empty and only name the tip's.
    return _currency(_get(row, "currency_code")) or _currency(_get(row, "tip_currency_code"))


def _trip_time(row: Row) -> Optional[datetime]:
    return parse_date(_get(row, "begintrip_timestamp_local", "request_timestamp_local", "request_timestamp_utc"))


def _common(lines: List[Row], name: str) -> Optional[str]:
    """The first value an order's rows give for `name` (they repeat it)."""
    return next((value for value in (_get(line, name) for line in lines) if value), None)


def _order_time(lines: List[Row]) -> Optional[datetime]:
    return parse_date(_common(lines, "Request_Time_Local")) or parse_date(_common(lines, "Create_Timestamp"))


def _group_orders(rows: List[Row]) -> Dict[str, List[Row]]:
    """An order's rows, by its id (else its time and restaurant)."""
    orders: Dict[str, List[Row]] = {}
    for row in rows:
        key = _get(row, "Order_UUID") or "|".join(
            _get(row, name) or "" for name in ("Request_Time_Local", "Restaurant_Name"))
        if key.strip("|"):
            orders.setdefault(key, []).append(row)
    return orders


def order_canceled(status: Optional[str]) -> bool:
    status = _word(status)
    return bool(status and _CANCELED_RE.search(status))


def _read_rows(path: Path) -> List[Row]:
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            return [row for row in csv.DictReader(handle) if any((v or "").strip() for v in row.values())]
    except (OSError, csv.Error):
        return []


def _clean_fields(fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kept = {key: value for key, value in fields.items() if value not in (None, "")}
    return kept or None


def file_name(path: Path) -> Optional[str]:
    """"rider_lifetime_trips-0.csv" -> "rider_lifetime_trips"."""
    match = _FILE_RE.match(path.name)
    return match.group("name").lower() if match else None


def _km(miles: Optional[float]) -> Optional[str]:
    return f"{miles * KM_PER_MILE:.1f} km" if miles is not None and miles >= 0 else None


def _minutes(seconds: Optional[float]) -> Optional[str]:
    return f"{seconds / 60:.0f} min" if seconds is not None and seconds >= 0 else None


# Columns of a ride kept out of `raw`: the card's last digits.
_TRIP_RAW_LEFT_OUT = {"card_number"}


@register
class UberImporter(BaseImporter):
    key = "uber"
    label = "Uber"
    type_labels = {
        TRIP_TYPE: "Course",
        CANCELLATION_FEE_TYPE: "Frais d'annulation",
        CANCELED_TRIP_TYPE: "Course annulée",
        EATS_ORDER_TYPE: "Commande Uber Eats",
        EATS_CANCELED_TYPE: "Commande Uber Eats annulée",
        EATS_ITEM_TYPE: "Article commandé",
        SUPPORT_TYPE: "Message à l'assistance",
    }

    def detect(self, root: Path) -> bool:
        return any(file_name(path) in _KNOWN_NAMES for path in root.rglob("*.csv"))

    def parse(self, root: Path) -> Iterator[NormalizedItem]:
        files = sorted(root.rglob("*.csv"))
        # A split file's parts are read together: an order can straddle two.
        rows: Dict[str, List[Row]] = {}
        for path in files:
            name = file_name(path)
            if name in ("rider_lifetime_trips", "eats_order_details", "customer_support_tickets"):
                rows.setdefault(name, []).extend(_read_rows(path))
        trips, orders = rows.get("rider_lifetime_trips", []), _group_orders(rows.get("eats_order_details", []))
        converter = Converter(
            [(_trip_time(row), _trip_currency(row), trip_rate(row)) for row in trips]
            + [(_order_time(lines), _currency(_common(lines, "Currency")), order_rate(lines))
               for lines in orders.values()]
        )
        readers: List[Callable[[], Iterable[NormalizedItem]]] = [
            lambda: self._trips(trips, converter),
            lambda: self._eats(orders, converter),
            lambda: self._support(rows.get("customer_support_tickets", [])),
        ]
        for read in readers:
            try:
                items = list(read())
            except Exception:
                continue  # a file that doesn't parse is skipped, not the export
            yield from items

    # -- rider_lifetime_trips -- one row per ride requested. Header (excerpt):
    # city_name, currency_code, product_type_name, request_timestamp_local,
    # begintrip_timestamp_local, dropoff_timestamp_local, begintrip_string,
    # destination_string, trip_distance_miles, trip_duration_seconds, status,
    # is_completed, original_fare_local, client_upfront_fare_local,
    # tip_amount_local_currency, cancellation_fee_local, surge_multiplier,
    # payment_type... The *_local timestamps are the city's time.

    def _trips(self, rows: List[Row], converter: Converter) -> Iterator[NormalizedItem]:
        for row in rows:
            try:
                item = self._trip(row, converter)
            except Exception:
                continue
            if item is not None:
                yield item

    def _trip(self, row: Row, converter: Converter) -> Optional[NormalizedItem]:
        requested = parse_date(_get(row, "request_timestamp_local", "request_timestamp_utc"))
        began = parse_date(_get(row, "begintrip_timestamp_local"))
        dropped = parse_date(_get(row, "dropoff_timestamp_local"))
        if requested is None and began is None:
            return None
        currency = _trip_currency(row)
        tip_currency = _currency(_get(row, "tip_currency_code")) or currency
        product = product_name(_get(row, "product_type_name", "global_product_name"))
        city = _get(row, "city_name")
        start, destination = _get(row, "begintrip_string"), _get(row, "destination_string")
        happened = trip_happened(row)
        fee = parse_number(_get(row, "cancellation_fee_local"))

        miles = parse_number(_get(row, "trip_distance_miles"))
        seconds = parse_number(_get(row, "trip_duration_seconds"))
        if seconds is None and began and dropped and dropped >= began:
            seconds = (dropped - began).total_seconds()
        fare = parse_number(_get(row, "original_fare_local"))
        if not fare:
            fare = parse_number(_get(row, "client_upfront_fare_local"))
        tip = parse_number(_get(row, "tip_amount_local_currency"))
        surge = parse_number(_get(row, "surge_multiplier"))

        when = began or requested
        rate = trip_rate(row)
        if happened:
            item_type, category, service = TRIP_TYPE, "Courses", product or "Uber"
            # The tip, in the ride's currency (it can be written in its own).
            tip_in_ride = tip if tip and tip_currency == currency else None
            paid = fare + (tip_in_ride or 0.0) if fare else None
        elif fee and fee > 0:
            item_type, category, paid, service = CANCELLATION_FEE_TYPE, "Courses annulées", fee, CANCELLATION_SERVICE
        else:
            item_type, category, paid, service = CANCELED_TRIP_TYPE, "Courses annulées", None, product or "Uber"
        converted = converter.convert(paid, currency, when, rate)

        fields = {
            "Montant": _money(converted, converter.main or currency),
            "Montant d'origine": _money(paid, currency) if paid is not None and currency != converter.main else None,
            SERVICE_FIELD: service,
            "Produit": product if item_type == CANCELLATION_FEE_TYPE else None,
            "Ville": city,
            "Départ": start,
            "Arrivée": destination,
            "Distance": _km(miles) if happened else None,
            "Durée": _minutes(seconds) if happened else None,
            "Attente du chauffeur": _minutes(parse_number(_get(row, "request_to_begin_duration_seconds"))),
            "Prix de la course": _money(fare, currency) if happened and tip else None,
            "Pourboire": _money(tip, tip_currency) if tip else None,
            "Frais d'annulation": _money(fee, currency) if fee and not happened else None,
            "Majoration": f"× {surge:.1f}" if surge and surge > 1 and parse_bool(row.get("is_surged")) is not False
            else None,
            "Statut": _label(_get(row, "status"), _TRIP_STATUS_LABELS),
            "Mode de paiement": _word(_get(row, "payment_type")),
            "Prise en charge": began.strftime("%d/%m/%Y %H:%M") if began else None,
            "Arrivée à": dropped.strftime("%d/%m/%Y %H:%M") if dropped else None,
            "Course programmée": _yes(row.get("is_scheduled_trip")),
            "Aéroport": _yes(row.get("is_airport_trip")),
            "Course partagée": _yes(row.get("is_pool_matched")),
            "Frais partagés": _yes(row.get("is_fare_split")),
        }
        if start and destination:
            title = f"{start} → {destination}"
        else:
            title = destination or start or f"Course {service}"
        key = _get(row, "request_timestamp_utc", "request_timestamp_local") or when.isoformat()
        return NormalizedItem(
            item_type=item_type,
            category=category,
            timestamp=when,
            title=title,
            content=city,
            author=service,
            context=f"uber-trip-{key}",
            fields=_clean_fields(fields),
            raw={k: v for k, v in row.items() if k not in _TRIP_RAW_LEFT_OUT},
        )

    # -- eats_order_details -- one row per article ordered. Header: City_Name,
    # Restaurant_Name, Request_Time_Local, Final_Delivery_Time_Local,
    # Order_Status, Item_Name, Item_quantity, Customizations,
    # Customization_Cost_Local, Special_Instructions, Item_Price, Order_Price,
    # Currency, Order_UUID, Device_Type, Create_Timestamp, ...,
    # Fulfillment_Type, Processed_Date, Customization_Details.

    def _eats(self, orders: Dict[str, List[Row]], converter: Converter) -> Iterator[NormalizedItem]:
        for key, lines in orders.items():
            try:
                yield from self._order(key, lines, converter)
            except Exception:
                continue

    def _order(self, key: str, lines: List[Row], converter: Converter) -> Iterator[NormalizedItem]:
        first = lines[0]

        def common(name: str) -> Optional[str]:
            return _common(lines, name)

        when = _order_time(lines)
        delivered = parse_date(common("Final_Delivery_Time_Local"))
        currency = _currency(common("Currency"))
        restaurant = common("Restaurant_Name")
        status = common("Order_Status")
        canceled = order_canceled(status)
        quantities = [parse_number(_get(line, "Item_quantity")) for line in lines]
        articles = sum(int(q) if q and q > 0 else 1 for q in quantities)
        context = f"uber-eats-{key}"
        total = parse_number(common("Order_Price"))
        converted = converter.convert(total, currency, when, order_rate(lines))

        fields = {
            "Montant": _money(converted, converter.main or currency) if not canceled else None,
            "Montant d'origine": _money(total, currency)
            if not canceled and total is not None and currency != converter.main else None,
            "Total de la commande": _money(total, currency) if canceled else None,
            SERVICE_FIELD: EATS_SERVICE,
            "Restaurant": restaurant,
            "Ville": common("City_Name"),
            "Articles": str(articles),
            "Statut": _label(status, _ORDER_STATUS_LABELS),
            "Mode": _label(common("Fulfillment_Type"), _FULFILLMENT_LABELS),
            "Livrée à": delivered.strftime("%d/%m/%Y %H:%M") if delivered else None,
            "Délai": _minutes((delivered - when).total_seconds())
            if when and delivered and timedelta(0) <= delivered - when <= timedelta(hours=6) else None,
            "Appareil": _word(common("Device_Type")),
        }
        yield NormalizedItem(
            item_type=EATS_CANCELED_TYPE if canceled else EATS_ORDER_TYPE,
            category=EATS_SERVICE,
            timestamp=when,
            title=restaurant or EATS_SERVICE,
            content=", ".join(n for n in (_get(line, "Item_Name") for line in lines) if n) or None,
            author=restaurant,
            context=context,
            fields=_clean_fields(fields),
            raw=first,
        )
        for line in lines:
            name = _get(line, "Item_Name")
            if not name:
                continue
            quantity = parse_number(_get(line, "Item_quantity"))
            line_fields = {
                "Restaurant": restaurant,
                "Quantité": str(int(quantity)) if quantity and quantity > 0 else None,
                "Prix": _money(parse_number(_get(line, "Item_Price")), currency),
                "Options": _get(line, "Customization_Details", "Customizations"),
                "Coût des options": _money(parse_number(_get(line, "Customization_Cost_Local")), currency)
                if parse_number(_get(line, "Customization_Cost_Local")) else None,
                "Instructions": _get(line, "Special_Instructions"),
            }
            yield NormalizedItem(
                item_type=EATS_ITEM_TYPE,
                category=EATS_SERVICE,
                timestamp=when,
                title=name,
                content=restaurant,
                author=restaurant,
                context=context,
                fields=_clean_fields(line_fields),
                raw=line,
            )

    # -- customer_support_tickets -- header: Creator, Message, Date.

    def _support(self, rows: List[Row]) -> Iterator[NormalizedItem]:
        for row in rows:
            message = _get(row, "Message")
            if not message:
                continue
            yield NormalizedItem(
                item_type=SUPPORT_TYPE,
                category="Assistance",
                timestamp=parse_date(_get(row, "Date")),
                title=message if len(message) <= 80 else message[:79].rstrip() + "…",
                content=message,
                author=_get(row, "Creator"),
                fields=_clean_fields({"Auteur": _get(row, "Creator")}),
                raw=row,
            )


def anonymization_kind(column: str) -> Optional[str]:
    """How app/anonymize.py treats one Uber column, beyond its generic CSV rule
    (dates jittered, numbers randomized, the rest replaced):

    - "enum": Uber's own vocabulary (a status, a product, a currency, a yes/no
      flag, a payment type, a device), kept only when it has the shape of one;
    - "label": a city, a restaurant, an article, an address -- replaced, but
      consistently, so the anonymized copy still ranks rides per city and
      orders per restaurant;
    - "id": an order's id, replaced consistently so its rows still group;
    - None: the generic rule."""
    name = column.strip().lower()
    if name in ("order_uuid",):
        return "id"
    if name in ("city_name", "restaurant_name", "item_name", "begintrip_string", "destination_string"):
        return "label"
    if name in ("currency_code", "tip_currency_code", "currency", "status", "order_status", "fulfillment_type",
                "product_type_name", "global_product_name", "payment_type", "device_type", "client_device",
                "profile_type", "flow", "ufp_type", "cancellation_type", "timezone") \
            or name.startswith(("is_", "has_")):
        return "enum"
    return None


def keeps_enum_value(value: str) -> bool:
    """For an "enum" column: whether the value has the shape of Uber's
    vocabulary ("COMPLETED", "UberX", "true", "EUR", "Europe/Paris") rather
    than of something a person wrote."""
    text = value.strip()
    return bool(_WORD_RE.match(text) or re.fullmatch(r"[A-Z][A-Za-z]+/[A-Z][A-Za-z_]+", text))
