"""Netflix's data export ("Compte › Sécurité et confidentialité › Télécharger vos
informations personnelles", netflix.com/account/getmyinfo).

The archive is a folder per theme (`CONTENT_INTERACTION/`, `PAYMENT_AND_BILLING/`,
`DEVICES/`...) holding plain CSVs with a header row, plus two cover PDFs. The
column names below were read off a real French export (11/2026, 27 files); the
values' shapes come from the same export where its anonymized copy kept them
(the timestamps) and from Netflix's own "Cover sheet" otherwise -- every
parser here treats a value it cannot read as absent, never as "now" or 0.

What is read, and what is not:

| File | Becomes |
|---|---|
| `CONTENT_INTERACTION/ViewingActivity.csv` | `netflix_view` (a film or an episode watched) / `netflix_preview` (a trailer, a teaser that autoplayed) |
| `CONTENT_INTERACTION/SearchHistory.csv` | `netflix_search` |
| `CONTENT_INTERACTION/MyList.csv` | `netflix_list_item` |
| `CONTENT_INTERACTION/Ratings.csv` | `netflix_rating` |
| `CONTENT_INTERACTION/IndicatedPreferences.csv` | `netflix_preference` |
| `PAYMENT_AND_BILLING/BillingHistory.csv` | `netflix_payment` (a billed period: the Achats tab) / `netflix_billing_event` (the rest) |
| `ACCOUNT/SubscriptionHistory.csv` | `netflix_subscription` |
| `DEVICES/Devices.csv` | `netflix_device` |
| `PROFILES/Profiles.csv` | `netflix_profile` (name, creation, maturity, language, autoplay -- not the e-mail or the birth date) |

Left out on purpose: `ACCOUNT/AccountDetails.csv` (the account holder's own
identity), `ACCOUNT/TermsOfUse.csv` (one row per acceptance of the terms, the
same date hundreds of times), `CLICKSTREAM/` (every page of the app opened),
`CONTENT_INTERACTION/PlaybackRelatedEvents.csv` (the raw play traces behind
ViewingActivity, which already holds what they add up to), `IP_ADDRESSES/`,
`MESSAGES/MessagesSentByNetflix.csv` (Netflix's own e-mails and push
notifications), `SURVEYS/`, `PROFILES/AvatarHistory.csv` and the PDFs.

Four points need a word of explanation:

* **One account, several people.** A Netflix account is shared by profiles,
  and every row names its own. The profile is the item's `context`, so the
  Vidéo tab ranks watch time per profile and a click lists that profile's
  views.

* **A title is "Show: Season: Episode".** An episode is written
  `La Casa de Papel: Partie 1: Épisode 1`, a film by its name alone -- which
  can hold a colon of its own (`Mission: Impossible`). The title is only split
  when its second part names a season ("Saison 2", "Partie 1", "Mini-série",
  "Season 3"...), so a film is never cut in two; the show (or the film) is the
  item's content, which the Vidéo tab groups by, and the episode stays in the
  fields.

* **Not every row is something watched.** A row with a `Supplemental Video
  Type` (TRAILER, HOOK, TEASER_TRAILER...) is a trailer that played in the
  catalogue, not a view: it becomes a `netflix_preview`, kept and browsable but
  out of the watch time.

* **A billed period is what counts as spend.** `BillingHistory.csv` mixes the
  monthly charge with the payment method's checks and other events, and
  writes one charge several times (the payment method's `payment_transaction`
  row, then the `SUBSCRIPTION` row once as NEW and once as APPROVED). Only a
  row carrying a service period and a positive amount, whose status is not a
  failure, can be a `netflix_payment` (the Achats tab and ShoppingStats, as
  `kind=subscription`), and only one per billed period: the most final one.
  Every other row stays browsable as a `netflix_billing_event`.
"""
import csv
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from app.importers.base import BaseImporter, NormalizedItem
from app.importers.registry import register

# (folder, file) pairs only Netflix's export is laid out with. One is enough to
# recognize it: the download page does not let you pick themes today, but an
# importer that demanded them all would return nothing if it ever did.
_KNOWN_FILES = {
    ("content_interaction", "viewingactivity.csv"),
    ("content_interaction", "searchhistory.csv"),
    ("content_interaction", "mylist.csv"),
    ("content_interaction", "ratings.csv"),
    ("content_interaction", "playbackrelatedevents.csv"),
    ("payment_and_billing", "billinghistory.csv"),
    ("clickstream", "clickstream.csv"),
    ("messages", "messagessentbynetflix.csv"),
}

VIEW_TYPE = "netflix_view"
PREVIEW_TYPE = "netflix_preview"
PAYMENT_TYPE = "netflix_payment"

# The second part of an episode's title: what makes "Show: X: Episode" an
# episode rather than a film whose name holds colons.
SEASON_RE = re.compile(
    r"^(saison|season|partie|part|volume|vol\.|livre|book|chapitre|chapter|collection|"
    r"mini-?s[ée]rie|s[ée]rie limit[ée]e|limited series)\b",
    re.IGNORECASE,
)

# The values of `Supplemental Video Type`: a trailer or a teaser that played
# on its own in the catalogue. Module-level (not private) because
# app/anonymize.py keeps them verbatim -- they are Netflix's own vocabulary.
SUPPLEMENTAL_TYPES = {
    "TRAILER", "TEASER_TRAILER", "HOOK", "RECAP", "PREVIEW", "PROMOTIONAL", "BUMPER", "CINEMAGRAPH",
    "SNEAK_PEEK", "BEHIND_THE_SCENES", "TITLE_SEQUENCE", "CLIP",
}
_SUPPLEMENTAL_LABELS = {
    "TRAILER": "Bande-annonce", "TEASER_TRAILER": "Teaser", "HOOK": "Extrait", "RECAP": "Résumé",
    "PREVIEW": "Aperçu", "PROMOTIONAL": "Promotion", "BUMPER": "Jingle",
}

# Ratings.csv's `Thumbs Value`: 0 is a rating withdrawn.
_THUMBS = {"0": "Retirée", "1": "Pas pour moi", "2": "J'aime", "3": "J'adore"}

# A status saying a billing row did not go through.
_FAILED_STATUS_RE = re.compile(r"declin|fail|error|refus|cancel|void", re.IGNORECASE)

# BillingHistory.csv writes each charge several times: a `payment_transaction`
# row (the payment method's side, no service period) and the `SUBSCRIPTION`
# row once per `Pmt Status` it went through (NEW, then APPROVED). Among the
# rows of one billed period, the one with the most final status is the
# payment; the others stay browsable as billing events.
_STATUS_RANK = {"APPROVED": 0, "SETTLED": 0, "COMPLETED": 0, "SUCCESS": 0, "NEW": 2, "PENDING": 2}
_STATUS_LABELS = {"APPROVED": "Accepté", "SETTLED": "Réglé", "NEW": "Créé", "PENDING": "En attente",
                  "DECLINED": "Refusé"}
_DESCRIPTION_LABELS = {"SUBSCRIPTION": "Abonnement", "PAYMENT_TRANSACTION": "Transaction du moyen de paiement"}

_CLOCK_RE = re.compile(r"^(\d+):([0-5]\d):([0-5]\d)$")
_YYYYMMDD_RE = re.compile(r"^(19|20)\d{6}$")

Row = Dict[str, str]


def _get(row: Row, *names: str) -> Optional[str]:
    for name in names:
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def parse_date(value: Any) -> Optional[datetime]:
    """A Netflix date, in whichever of its shapes: "2025-10-27 11:14:59" (UTC,
    most files), the same with a "T" or fractional seconds, a bare
    "2025-10-27", or "20251027" (SubscriptionHistory's plan changes, the
    survey). Anything else is absent."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if _YYYYMMDD_RE.match(text):
        try:
            return datetime.strptime(text, "%Y%m%d")
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def parse_clock(value: Any) -> Optional[int]:
    """"0:42:13" / "00:42:13" -> seconds. Anything else is absent."""
    if not isinstance(value, str):
        return None
    match = _CLOCK_RE.match(value.strip())
    if not match:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def split_title(title: str) -> Tuple[str, Optional[str], Optional[str]]:
    """(show or film, season, episode) out of a ViewingActivity title."""
    parts = [part.strip() for part in title.split(": ")]
    if len(parts) >= 3 and SEASON_RE.match(parts[1]):
        return parts[0], parts[1], ": ".join(parts[2:])
    if len(parts) == 2 and SEASON_RE.match(parts[1]):
        return parts[0], parts[1], None
    return title.strip(), None, None


def _amount(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return float(value.strip().replace(",", "."))
    except ValueError:
        return None


def _money(value: Optional[float], currency: Optional[str]) -> Optional[str]:
    """Stored the way every other amount in the app is ("9.99 EUR")."""
    if value is None:
        return None
    return f"{value:.2f} {currency}" if currency else f"{value:.2f}"


def _yes_no(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    return "Oui" if value.strip().lower() in ("1", "true", "yes", "oui") else "Non"


def _date_fr(value: Any) -> Optional[str]:
    parsed = parse_date(value)
    return parsed.strftime("%d/%m/%Y") if parsed else None


def _read_rows(path: Path) -> List[Row]:
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            return [row for row in csv.DictReader(handle) if any((v or "").strip() for v in row.values())]
    except (OSError, csv.Error):
        return []


def _clean_fields(fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kept = {key: value for key, value in fields.items() if value not in (None, "")}
    return kept or None


def _per_row(normalize: Callable[[Row], Optional[NormalizedItem]]) -> Callable[[List[Row]], Iterator[NormalizedItem]]:
    """One item per row; a row that doesn't parse is skipped, never the
    whole file."""
    def read(rows: List[Row]) -> Iterator[NormalizedItem]:
        for row in rows:
            try:
                item = normalize(row)
            except Exception:
                continue
            if item is not None:
                yield item
    return read


@register
class NetflixImporter(BaseImporter):
    key = "netflix"
    label = "Netflix"
    type_labels = {
        VIEW_TYPE: "Visionnage",
        PREVIEW_TYPE: "Bande-annonce",
        "netflix_search": "Recherche",
        "netflix_list_item": "Titre de Ma liste",
        "netflix_rating": "Évaluation",
        "netflix_preference": "Préférence indiquée",
        PAYMENT_TYPE: "Paiement",
        "netflix_billing_event": "Opération de facturation",
        "netflix_subscription": "Abonnement",
        "netflix_device": "Appareil",
        "netflix_profile": "Profil",
    }

    def detect(self, root: Path) -> bool:
        for path in root.rglob("*.csv"):
            if (path.parent.name.lower(), path.name.lower()) in _KNOWN_FILES:
                return True
        return False

    def parse(self, root: Path) -> Iterator[NormalizedItem]:
        # Each reader gets one row at a time, except the billing one, which
        # reads its file whole: a charge spans several rows.
        Reader = Callable[[List[Row]], Iterable[NormalizedItem]]
        readers: List[Tuple[str, str, Reader]] = [
            ("content_interaction", "viewingactivity.csv", _per_row(self._view)),
            ("content_interaction", "searchhistory.csv", _per_row(self._search)),
            ("content_interaction", "mylist.csv", _per_row(self._list_item)),
            ("content_interaction", "ratings.csv", _per_row(self._rating)),
            ("content_interaction", "indicatedpreferences.csv", _per_row(self._preference)),
            ("payment_and_billing", "billinghistory.csv", self._billing),
            ("account", "subscriptionhistory.csv", _per_row(self._subscription)),
            ("devices", "devices.csv", _per_row(self._device)),
            ("profiles", "profiles.csv", _per_row(self._profile)),
        ]
        files = sorted(root.rglob("*.csv"))
        for folder, name, read in readers:
            for path in files:
                if (path.parent.name.lower(), path.name.lower()) != (folder, name):
                    continue
                try:
                    items = list(read(_read_rows(path)))
                except Exception:
                    continue  # a file that doesn't parse is skipped, not the export
                yield from items

    # -- ViewingActivity.csv -- header: Profile Name, Start Time, Duration,
    # Attributes, Title, Supplemental Video Type, Device Type, Bookmark,
    # Latest Bookmark, Country. Start Time is UTC.

    def _view(self, row: Row) -> Optional[NormalizedItem]:
        title = _get(row, "Title")
        if not title:
            return None
        show, season, episode = split_title(title)
        supplemental = _get(row, "Supplemental Video Type")
        watched = parse_clock(_get(row, "Duration"))
        attributes = _get(row, "Attributes") or ""
        fields = {
            "Durée vue": f"{watched / 60:.0f} min" if watched is not None else None,
            "Appareil": _get(row, "Device Type"),
            "Profil": _get(row, "Profile Name"),
            "Série": show if season else None,
            "Saison": season,
            "Épisode": episode,
            "Position": _get(row, "Bookmark"),
            # "Not latest view" on every view but a title's last one: moves at
            # every export (dedup.VOLATILE_FIELDS).
            "Dernière position": _get(row, "Latest Bookmark"),
            "Lecture automatique": "Oui" if "autoplayed" in attributes.lower() else None,
            "Pays": _get(row, "Country"),
        }
        if supplemental:
            fields["Type"] = _SUPPLEMENTAL_LABELS.get(supplemental.upper(), supplemental)
        return NormalizedItem(
            item_type=PREVIEW_TYPE if supplemental else VIEW_TYPE,
            category="Bandes-annonces" if supplemental else "Visionnages",
            timestamp=parse_date(_get(row, "Start Time")),
            title=title,
            content=show,
            context=_get(row, "Profile Name"),
            fields=_clean_fields(fields),
            raw=row,
        )

    # -- SearchHistory.csv -- header: Profile Name, Device, Is Kids, Query
    # Typed, Displayed Name, Action, Section, Utc Timestamp, Country Iso Code.

    def _search(self, row: Row) -> Optional[NormalizedItem]:
        query = _get(row, "Query Typed")
        shown = _get(row, "Displayed Name")
        if not query and not shown:
            return None
        return NormalizedItem(
            item_type="netflix_search", category="Recherches",
            timestamp=parse_date(_get(row, "Utc Timestamp")),
            title=query or shown, content=shown,
            context=_get(row, "Profile Name"),
            fields=_clean_fields({
                "Profil": _get(row, "Profile Name"),
                "Titre proposé": shown,
                "Action": _get(row, "Action"),
                "Rubrique": _get(row, "Section"),
                "Appareil": _get(row, "Device"),
                "Profil enfant": _yes_no(_get(row, "Is Kids")),
            }),
            raw=row,
        )

    # -- MyList.csv -- header: Profile Name, Title Name, Country, Utc Title Add Date.

    def _list_item(self, row: Row) -> Optional[NormalizedItem]:
        title = _get(row, "Title Name")
        if not title:
            return None
        return NormalizedItem(
            item_type="netflix_list_item", category="Ma liste",
            timestamp=parse_date(_get(row, "Utc Title Add Date")),
            title=title, context=_get(row, "Profile Name"),
            fields=_clean_fields({"Profil": _get(row, "Profile Name"), "Pays": _get(row, "Country")}),
            raw=row,
        )

    # -- Ratings.csv -- header: Profile Name, Title Name, Rating Type, Star
    # Value, Thumbs Value, Device Model, Event Utc Ts, Region View Date.

    def _rating(self, row: Row) -> Optional[NormalizedItem]:
        title = _get(row, "Title Name")
        if not title:
            return None
        thumbs = _get(row, "Thumbs Value")
        stars = _get(row, "Star Value")
        return NormalizedItem(
            item_type="netflix_rating", category="Évaluations",
            timestamp=parse_date(_get(row, "Event Utc Ts")),
            title=title, context=_get(row, "Profile Name"),
            fields=_clean_fields({
                "Profil": _get(row, "Profile Name"),
                "Avis": _THUMBS.get(thumbs, thumbs) if thumbs else None,
                "Étoiles": f"{stars}/5" if stars else None,
                "Appareil": _get(row, "Device Model"),
            }),
            raw=row,
        )

    # -- IndicatedPreferences.csv -- header: Profile Name, Show, Has Watched,
    # Is Interested, Event Date (the titles picked when a profile was created).

    def _preference(self, row: Row) -> Optional[NormalizedItem]:
        show = _get(row, "Show")
        if not show:
            return None
        return NormalizedItem(
            item_type="netflix_preference", category="Préférences",
            timestamp=parse_date(_get(row, "Event Date")),
            title=show, context=_get(row, "Profile Name"),
            fields=_clean_fields({
                "Profil": _get(row, "Profile Name"),
                "Intéressé": _yes_no(_get(row, "Is Interested")),
                "Déjà vu": _yes_no(_get(row, "Has Watched")),
            }),
            raw=row,
        )

    # -- BillingHistory.csv -- header: Transaction Date, Service Period Start
    # Date, Service Period End Date, Description, Payment Type, Mop Last 4,
    # Mop Creation Date, Mop Pmt Processor Desc, Item Price Amt, Currency, Tax
    # Amt, Gross Sale Amt, Pmt Txn Type, Pmt Status, Final Invoice Result,
    # Country, Next Billing Date. `Mop Last 4` (the card's last digits, or a
    # PayPal agreement id) is left out, raw row included. `Item Price Amt`
    # includes the tax in some exports and not in others: the price before
    # tax is the gross amount minus the tax.

    def _billing(self, rows: List[Row]) -> Iterator[NormalizedItem]:
        chosen: Dict[Tuple[str, ...], Tuple[int, int]] = {}
        for index, row in enumerate(rows):
            key = self._billed_period(row)
            if key is None:
                continue
            rank = _STATUS_RANK.get((_get(row, "Pmt Status") or "").upper(), 1)
            if key not in chosen or rank < chosen[key][0]:
                chosen[key] = (rank, index)
        payments = {index for _, index in chosen.values()}
        for index, row in enumerate(rows):
            item = self._billing_item(row, index in payments)
            if item is not None:
                yield item

    @staticmethod
    def _billed_period(row: Row) -> Optional[Tuple[str, ...]]:
        """The billed period a row charges, or None (no period, nothing
        charged, or a failed charge)."""
        start = _get(row, "Service Period Start Date")
        gross = _amount(_get(row, "Gross Sale Amt"))
        status = " ".join(s for s in (_get(row, "Pmt Status"), _get(row, "Final Invoice Result")) if s)
        if not start or gross is None or gross <= 0 or _FAILED_STATUS_RE.search(status):
            return None
        return (_get(row, "Transaction Date") or "", start, _get(row, "Service Period End Date") or "",
                f"{gross:.2f}")

    def _billing_item(self, row: Row, billed: bool) -> Optional[NormalizedItem]:
        when = parse_date(_get(row, "Transaction Date"))
        if when is None:
            return None
        currency = _get(row, "Currency")
        gross = _amount(_get(row, "Gross Sale Amt"))
        tax = _amount(_get(row, "Tax Amt"))
        start, end = _get(row, "Service Period Start Date"), _get(row, "Service Period End Date")
        statuses = [s for s in (_get(row, "Pmt Status"), _get(row, "Final Invoice Result")) if s]
        status = " / ".join(_STATUS_LABELS.get(s.upper(), s) for s in statuses) or None
        description = _get(row, "Description")
        offer = _DESCRIPTION_LABELS.get((description or "").upper(), description)
        period = None
        if start:
            period = f"du {_date_fr(start) or start}" + (f" au {_date_fr(end) or end}" if end else "")
        fields = {
            "Montant": _money(gross, currency),
            "Prix hors taxes": _money(round(gross - tax, 2), currency) if gross is not None and tax else None,
            "Taxes": _money(tax, currency),
            "Offre": offer,
            "Période": period,
            "Mode de paiement": _get(row, "Payment Type"),
            "Opération": _get(row, "Pmt Txn Type"),
            "Statut": status,
            # Moves on every later charge.
            "Prochaine facturation": _date_fr(_get(row, "Next Billing Date")),
        }
        return NormalizedItem(
            item_type=PAYMENT_TYPE if billed else "netflix_billing_event",
            category="Facturation",
            timestamp=when,
            title=offer or "Netflix",
            # The "order" the purchases page counts: one per transaction.
            context=f"netflix-{when.isoformat()}",
            fields=_clean_fields(fields),
            raw={key: value for key, value in row.items() if (key or "").strip().lower() != "mop last 4"},
        )

    # -- SubscriptionHistory.csv -- header: Subscription Opened Ts, Subscription
    # Closed Ts, Is Customer Initiated Cancel, Is Free Trial At Signup, Signup
    # Plan Category, Signup Max Concurrent Streams, Signup Max Streaming
    # Quality, Plan Change Date (YYYYMMDD), Plan Change Old/New Category,
    # Max Concurrent Streams and Max Streaming Quality. A row is a plan change
    # when it has a change date, the subscription's opening otherwise.

    def _subscription(self, row: Row) -> Optional[NormalizedItem]:
        change = parse_date(_get(row, "Plan Change Date"))
        opened = parse_date(_get(row, "Subscription Opened Ts"))
        when = change or opened
        if when is None:
            return None
        if change:
            old, new = _get(row, "Plan Change Old Category"), _get(row, "Plan Change New Category")
            title = f"Changement d'offre : {old or '?'} → {new or '?'}"
        else:
            title = f"Abonnement : {_get(row, 'Signup Plan Category') or '?'}"
        return NormalizedItem(
            item_type="netflix_subscription", category="Abonnement",
            timestamp=when, title=title,
            fields=_clean_fields({
                "Ouvert le": _date_fr(_get(row, "Subscription Opened Ts")),
                "Fermé le": _date_fr(_get(row, "Subscription Closed Ts")),
                "Résiliation par l'abonné": _yes_no(_get(row, "Is Customer Initiated Cancel")),
                "Essai gratuit": _yes_no(_get(row, "Is Free Trial At Signup")),
                "Offre à l'inscription": _get(row, "Signup Plan Category"),
                "Ancienne offre": _get(row, "Plan Change Old Category"),
                "Nouvelle offre": _get(row, "Plan Change New Category"),
                "Écrans simultanés": _get(row, "Plan Change New Max Concurrent Streams",
                                          "Signup Max Concurrent Streams"),
                "Qualité maximale": _get(row, "Plan Change New Max Streaming Quality",
                                         "Signup Max Streaming Quality"),
            }),
            raw=row,
        )

    # -- Devices.csv -- one row per device and profile: Profile Name, Esn
    # (the device serial, left out), Device Type, Acct/Profile First/Last
    # Playback Date (and their "For User Generated Plays" variants),
    # Deactivation Time. Dated by the device's first playback on the account.

    def _device(self, row: Row) -> Optional[NormalizedItem]:
        device = _get(row, "Device Type")
        if not device:
            return None
        return NormalizedItem(
            item_type="netflix_device", category="Appareils",
            timestamp=parse_date(_get(row, "Profile First Playback Date", "Acct First Playback Date")),
            title=device, context=_get(row, "Profile Name"),
            fields=_clean_fields({
                "Profil": _get(row, "Profile Name"),
                "Premier visionnage": _date_fr(_get(row, "Profile First Playback Date", "Acct First Playback Date")),
                "Dernier visionnage": _date_fr(_get(row, "Profile Last Playback Date", "Acct Last Playback Date")),
                "Désactivé le": _date_fr(_get(row, "Deactivation Time")),
            }),
            raw=row,
        )

    # -- Profiles.csv -- header: Profile Name, Email Address, Game Handle,
    # Profile Creation Time, Maturity Level, Gender, Date Of Birth, Primary
    # Lang, Has Auto Playback, Max Stream Quality, Profile Lock Enabled,
    # Profile Transferred... Only how the profile is set up is kept: its
    # e-mail, gender and birth date are the person's, not the profile's.

    def _profile(self, row: Row) -> Optional[NormalizedItem]:
        name = _get(row, "Profile Name")
        if not name:
            return None
        return NormalizedItem(
            item_type="netflix_profile", category="Profils",
            timestamp=parse_date(_get(row, "Profile Creation Time")),
            title=name, context=name,
            fields=_clean_fields({
                "Classification": _get(row, "Maturity Level"),
                "Langue": _get(row, "Primary Lang"),
                "Lecture automatique": _yes_no(_get(row, "Has Auto Playback")),
                "Qualité maximale": _get(row, "Max Stream Quality"),
                "Verrouillé": _yes_no(_get(row, "Profile Lock Enabled")),
            }),
            raw={key: value for key, value in row.items()
                 if key not in ("Email Address", "Date Of Birth", "Gender", "Game Handle")},
        )


def anonymization_kind(column: str) -> Optional[str]:
    """How app/anonymize.py treats one Netflix column, beyond its generic CSV
    rule (dates jittered, numbers randomized, the rest replaced):

    - "profile": a profile name, replaced by the same fake name everywhere, so
      the anonymized copy still ranks views per profile;
    - "title": a title, each ": "-separated part replaced consistently and a
      season part ("Saison 2") kept, so an episode still splits into its show;
    - "label": a device, a plan, a payment type -- replaced, but consistently;
    - "enum": Netflix's own vocabulary (a supplemental video type, a currency
      code, a billing status), kept only when it has the shape of one;
    - "amount": a billed amount, randomized but consistently, so the rows a
      charge is written on still match;
    - None: the generic rule."""
    name = column.strip().lower()
    if name == "profile name":
        return "profile"
    if name in ("title", "title name", "show", "displayed name"):
        return "title"
    if name in ("device type", "device", "device model", "description", "payment type",
                "signup plan category", "plan change old category", "plan change new category"):
        return "label"
    if name in ("supplemental video type", "currency", "pmt status", "final invoice result", "pmt txn type"):
        return "enum"
    if name in ("gross sale amt", "item price amt", "tax amt"):
        return "amount"
    return None


def keeps_enum_value(column: str, value: str) -> bool:
    """For an "enum" column: whether the value is Netflix's vocabulary (and so
    safe to keep) rather than something written by a person."""
    name = column.strip().lower()
    text = value.strip()
    if name == "supplemental video type":
        return text.upper() in SUPPLEMENTAL_TYPES
    if name == "currency":
        return bool(re.fullmatch(r"[A-Z]{3}", text))
    # A billing row's status and operation: Netflix's own upper-case codes
    # (APPROVED, SETTLED, SALE...), which say whether it was charged.
    return bool(re.fullmatch(r"[A-Z][A-Z_]{1,30}", text))
