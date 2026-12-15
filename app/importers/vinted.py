"""Vinted's data export ("Paramètres › Confidentialité › Télécharger mes données").

A Vinted export is a zip of HTML pages, one folder per theme (`orders/`,
`messages/`, `feedback/`, `listings/`...), each holding an `index.html`, plus
photos and PDF invoices. The pages are meant to be read in a browser, but every
value in them is tagged with schema.org-style microdata: `<span itemprop=
"order_value">4.5 EUR</span>`, `<meta itemprop="city" content="...">`. The
`itemprop` names are what this importer reads -- never the French labels around
them, which are wording. Everything below was read off a real French export
(12/2026, 78 orders, 101 conversations) rather than off a documentation, which
does not exist for this export.

Three points need a word of explanation:

* **An order does not say who bought it.** Its `buyer` and `seller` both read
  "Aucune donnée" on every order but the newest ones, which name the account.
  What does tell is the Vinted wallet line: a purchase states how much of it was
  spent ("0.0 EUR" when the card paid), a sale states "Aucune donnée Aucune
  donnée" -- a seller pays nothing. On the real export this split matches the
  payouts to the cent: the sales' total, minus what the wallet paid in
  purchases, is exactly what was transferred to the bank. When the buyer or the
  seller is named, that wins.

* **The order's value is the articles' price, not what was paid.** A purchase
  paid from the wallet shows the whole sum taken from it -- postage and buyer
  protection included (a 5.0 EUR pram cost 10.3 EUR) -- while one paid by card
  shows nothing of that. Only the article price is the same on both, so it is
  the purchase's amount; the wallet sum is kept as a field of its own.

* **Only the account's own messages are there.** Each conversation lists who it
  was with and its subject, then the messages its owner sent, signed "Toi" --
  never the other side's (sent_messages_only). The owner's login, from
  `profile/`, signs them here, so the Messagerie tab knows them as the owner's.

A cancelled order is neither spent nor earned: it is an item of its own
(`vinted_cancelled_order`), kept out of the Achats page.
"""
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

import lxml.html

from app.importers.base import BaseImporter, NormalizedItem
from app.importers.registry import register
from app.importers.utils import guess_media_type

PURCHASE_TYPE = "vinted_purchase"
SALE_TYPE = "vinted_sale"
CANCELLED_TYPE = "vinted_cancelled_order"
PAYOUT_TYPE = "vinted_payout"
LISTING_TYPE = "vinted_listing"
FAVOURITE_TYPE = "vinted_favourite"
REVIEW_TYPE = "vinted_review"
REVIEW_RECEIVED_TYPE = "vinted_review_received"
CONVERSATION_TYPE = "vinted_conversation"
SAVED_SEARCH_TYPE = "vinted_saved_search"
ACCOUNT_TYPE = "vinted_account"

# What Vinted writes where it withholds a value -- on an order's buyer and
# seller, and twice over on a sale's wallet line.
NO_DATA = "Aucune donnée"
# How the export signs the account's own messages.
OWNER_SIGNATURE = "Toi"
# The order status that means nothing changed hands.
_CANCELLED_STATUS = "commande annulée"

# Values the anonymizer keeps as they are (app/anonymize.py): the export's own
# vocabulary, which an importer matches on, not the person's data.
KEPT_VALUES = {NO_DATA, f"{NO_DATA} {NO_DATA}", OWNER_SIGNATURE, "-"}
# Fields whose value is Vinted's vocabulary (a status, a carrier, a size or a
# brand), kept by the anonymizer when short enough to be one.
VOCABULARY_PROPS = {
    "status", "rating", "carrier_name", "enabled_status", "kyc_status", "verification_status", "nps_status",
    "brand", "size", "color", "parcel_size", "country_code", "user_language", "currency", "voluntary_2fa",
    "phone_number_0_verified", "system_message_count", "views_count", "favourite_count",
}
# Fields holding a member's login: replaced, but the same login by the same
# fake one everywhere, so an anonymized copy still tells the owner apart.
LOGIN_PROPS = {"login", "buyer", "seller", "username", "opposite_login"}

_AMOUNT_RE = re.compile(r"-?\d+(?:\.\d+)?")
_DATE_FORMATS = ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d")


def _clean(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = " ".join(value.split())
    return text or None


def _known(value: Optional[str]) -> Optional[str]:
    """A value, unless it is Vinted's "Aucune donnée" (or empty)."""
    text = _clean(value)
    return None if not text or text.startswith(NO_DATA) or text == "-" else text


def parse_date(value: Optional[str]) -> Optional[datetime]:
    """"2024-03-12 14:33:00 +0100", "2024-11-10T18:15:27.000Z" or "2024-03-12":
    in UTC, kept without its zone like every timestamp in the app."""
    text = _clean(value)
    if not text:
        return None
    when = None
    for fmt in _DATE_FORMATS:
        try:
            when = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if when is None:
        try:
            when = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return when


def parse_amount(value: Optional[str]) -> Optional[float]:
    """"4.5 EUR" -> 4.5; None for "Aucune donnée" or no number."""
    text = _known(value)
    match = _AMOUNT_RE.search(text) if text else None
    return float(match.group()) if match else None


def _currency(value: Optional[str]) -> str:
    text = _known(value) or ""
    parts = text.split()
    return parts[-1].upper() if len(parts) > 1 and parts[-1].isalpha() else "EUR"


def _euros(amount: Optional[float], currency: str = "EUR") -> Optional[str]:
    """Stored the way every other amount in the app is ("35.00 EUR")."""
    return None if amount is None else f"{amount:.2f} {currency}"


def _page(root: Path, name: str):
    path = root / name / "index.html"
    if not path.is_file() or not path.stat().st_size:
        return None
    try:
        return lxml.html.parse(str(path)).getroot()
    except Exception:
        return None


def _value(element) -> Optional[str]:
    """What an itemprop element holds: a <meta>'s content, an <img>'s source,
    otherwise its text."""
    if element.tag == "meta":
        return _clean(element.get("content"))
    if element.tag == "img":
        return element.get("src")
    return _clean(element.text_content())


def _prop(scope, name: str) -> Optional[str]:
    found = scope.xpath(f".//*[@itemprop='{name}']")
    return _value(found[0]) if found else None


def _props(scope, names: Tuple[str, ...]) -> Dict[str, Optional[str]]:
    return {name: _prop(scope, name) for name in names}


def _fields(pairs) -> Optional[Dict[str, str]]:
    fields = {label: value for label, value in pairs if value not in (None, "")}
    return fields or None


def _media(base: Path, folder: str, src: Optional[str], prefix: str) -> Optional[Tuple[str, str]]:
    """A photo the page links to, as (path from the import's root, type), if
    the file is there. `prefix` is the folder the export sits in, if any."""
    if not src or re.match(r"^[a-z][a-z0-9+.-]*:", src, re.IGNORECASE):
        return None
    relative = f"{folder}/{src}"
    if not (base / relative).is_file():
        return None
    return prefix + relative, guess_media_type(relative)


def find_root(root: Path) -> Optional[Path]:
    """The folder holding the export's pages: the archive's root, or the one
    folder it was zipped in."""
    for candidate in [root, *sorted(p for p in root.iterdir() if p.is_dir())] if root.is_dir() else []:
        index = candidate / "index.html"
        if (candidate / "orders" / "index.html").is_file() and index.is_file():
            try:
                head = index.read_bytes()[:4096].decode("utf-8", errors="replace")
            except OSError:
                continue
            if "Vinted" in head:
                return candidate
    return None


@register
class VintedImporter(BaseImporter):
    key = "vinted"
    label = "Vinted"
    type_labels = {
        PURCHASE_TYPE: "Achat",
        SALE_TYPE: "Vente",
        CANCELLED_TYPE: "Commande annulée",
        PAYOUT_TYPE: "Virement",
        LISTING_TYPE: "Annonce",
        FAVOURITE_TYPE: "Favori",
        REVIEW_TYPE: "Avis donné",
        REVIEW_RECEIVED_TYPE: "Avis reçu",
        CONVERSATION_TYPE: "Conversation",
        SAVED_SEARCH_TYPE: "Recherche enregistrée",
        ACCOUNT_TYPE: "Compte",
    }
    owner_item_type = ACCOUNT_TYPE
    sent_messages_only = True

    def detect(self, root: Path) -> bool:
        return find_root(root) is not None

    def parse(self, root: Path) -> Iterator[NormalizedItem]:
        base = find_root(root)
        if base is None:
            return
        prefix = "" if base == root else base.relative_to(root).as_posix() + "/"
        owner = None
        profile = _page(base, "profile")
        if profile is not None:
            account = self._account(profile)
            if account is not None:
                owner = account.title
                yield account
        yield from self._orders(base, owner)
        for parser in (self._payouts, self._favourites, self._reviews, self._saved_searches, self._logins):
            yield from parser(base)
        yield from self._listings(base, prefix)
        yield from self._messages(base, root, prefix, owner or OWNER_SIGNATURE)

    # -- profile/ ---------------------------------------------------------------

    def _account(self, page) -> Optional[NormalizedItem]:
        p = _props(page, ("login", "created_on", "user_city", "user_country", "user_language",
                          "verification_status"))
        login = _known(p["login"])
        if not login:
            return None
        return NormalizedItem(
            item_type=ACCOUNT_TYPE, category="Compte", timestamp=parse_date(p["created_on"]), title=login,
            fields=_fields([("Inscrit le", p["created_on"]), ("Ville", _known(p["user_city"])),
                            ("Pays", _known(p["user_country"])), ("Langue", _known(p["user_language"])),
                            ("Vérification", _known(p["verification_status"]))]),
        )

    # -- orders/ ----------------------------------------------------------------

    def _orders(self, base: Path, owner: Optional[str]) -> Iterator[NormalizedItem]:
        page = _page(base, "orders")
        if page is None:
            return
        for cell in page.find_class("cell"):
            p = _props(cell, ("order_purchased", "status", "last_updated", "seller", "buyer", "order_value",
                              "wallet_amount"))
            if p["order_value"] is None:
                continue  # the page's own header cell
            yield from self._order(cell, p, owner)

    @staticmethod
    def order_role(buyer: Optional[str], seller: Optional[str], wallet: Optional[str],
                   owner: Optional[str]) -> str:
        """"purchase" or "sale" (see the module's docstring)."""
        if owner and _known(buyer) == owner:
            return "purchase"
        if owner and _known(seller) == owner:
            return "sale"
        return "sale" if (_clean(wallet) or "").startswith(NO_DATA) else "purchase"

    def _order(self, cell, p: Dict[str, Optional[str]], owner: Optional[str]) -> Iterator[NormalizedItem]:
        when = parse_date(p["order_purchased"])
        status = _clean(p["status"])
        role = self.order_role(p["buyer"], p["seller"], p["wallet_amount"], owner)
        cancelled = (status or "").lower() == _CANCELLED_STATUS
        currency = _currency(p["order_value"])
        wallet = parse_amount(p["wallet_amount"]) if role == "purchase" else None
        # Several articles bought together share their order: this is its key.
        order_key = f"Commande du {_clean(p['order_purchased']) or '?'}"
        lines = [(_prop(li, "item_title"), parse_amount(_prop(li, "item_price")))
                 for li in cell.xpath(".//*[@itemprop='items']//*[@itemscope]") if _prop(li, "item_title") is not None]
        if not lines:
            lines = [(None, parse_amount(p["order_value"]))]
        counterpart = _known(p["seller"] if role == "purchase" else p["buyer"])
        for title, price in lines:
            fields = _fields([
                ("Montant", _euros(price, currency)),
                ("Montant de la commande", _euros(parse_amount(p["order_value"]), currency)),
                # What the wallet paid, postage and protection included (purchases only).
                ("Porte-monnaie Vinted", _euros(wallet, currency) if wallet else None),
                ("Mode de paiement", ("Porte-monnaie Vinted" if wallet else "Hors porte-monnaie")
                 if role == "purchase" else None),
                ("Rôle", "Achat" if role == "purchase" else "Vente"),
                ("Vendeur" if role == "purchase" else "Acheteur", counterpart),
                ("Statut", status),
                ("Dernière mise à jour", _clean(p["last_updated"])),
            ])
            item_type = CANCELLED_TYPE if cancelled else PURCHASE_TYPE if role == "purchase" else SALE_TYPE
            yield NormalizedItem(
                item_type=item_type,
                category="Annulations" if cancelled else "Achats" if role == "purchase" else "Ventes",
                timestamp=when,
                # The article goes in `content`: where the Achats page reads a
                # purchase line's product from (stats.build_purchase_list).
                content=_clean(title) or "Article",
                context=order_key,
                fields=fields,
            )

    # -- payouts/, listings/, favourite_items/ -------------------------------------

    def _payouts(self, base: Path) -> Iterator[NormalizedItem]:
        page = _page(base, "payouts")
        if page is None:
            return
        for cell in page.find_class("cell"):
            p = _props(cell, ("status", "amount", "currency", "created_at"))
            amount = parse_amount(p["amount"])
            if amount is None:
                continue
            yield NormalizedItem(
                item_type=PAYOUT_TYPE, category="Virements", timestamp=parse_date(p["created_at"]),
                title="Virement vers le compte bancaire",
                fields=_fields([("Montant", _euros(amount, (_known(p["currency"]) or "EUR").upper())),
                                ("Statut", _known(p["status"]))]),
            )

    def _listings(self, base: Path, prefix: str) -> Iterator[NormalizedItem]:
        page = _page(base, "listings")
        if page is None:
            return
        for cell in page.find_class("cell"):
            p = _props(cell, ("title", "description", "brand", "size", "status", "color", "parcel_size",
                              "views_count", "favourite_count", "created_at", "order_value"))
            if not p["title"]:
                continue
            media = [m for m in (_media(base, "listings", _value(e), prefix) for e in cell.xpath(".//*[@itemprop='item_photo']"))
                     if m]
            yield NormalizedItem(
                item_type=LISTING_TYPE, category="Annonces", timestamp=parse_date(p["created_at"]),
                title=p["title"], content=_known(p["description"]),
                fields=_fields([("Prix", _euros(parse_amount(p["order_value"]), _currency(p["order_value"]))),
                                ("Marque", _known(p["brand"])), ("Taille", _known(p["size"])),
                                ("État", _known(p["status"])), ("Couleur", _known(p["color"])),
                                ("Taille du colis", _known(p["parcel_size"])), ("Vues", _known(p["views_count"])),
                                ("Favoris", _known(p["favourite_count"]))]),
                media=media,
            )

    def _favourites(self, base: Path) -> Iterator[NormalizedItem]:
        page = _page(base, "favourite_items")
        if page is None:
            return
        for scope in page.xpath("//*[@itemscope]"):
            link = scope.xpath(".//*[@itemprop='link_to_item']")
            if not link:
                continue
            yield NormalizedItem(
                item_type=FAVOURITE_TYPE, category="Favoris", timestamp=parse_date(_prop(scope, "created_at")),
                title=_clean(link[0].text_content()) or "Article",
                fields=_fields([("Vendeur", _known(_prop(scope, "username"))), ("Lien", link[0].get("href"))]),
            )

    # -- feedback/ ----------------------------------------------------------------

    def _reviews(self, base: Path) -> Iterator[NormalizedItem]:
        page = _page(base, "feedback")
        if page is None:
            return
        for group, item_type, label in (("feedback_given", REVIEW_TYPE, "Membre noté"),
                                        ("feedback_received", REVIEW_RECEIVED_TYPE, "Auteur")):
            for container in page.xpath(f"//*[@itemprop='{group}']"):
                for scope in container.xpath(".//*[@itemscope]"):
                    p = _props(scope, ("username", "rating", "date", "text"))
                    if p["date"] is None and p["text"] is None:
                        continue
                    rating = _known(p["rating"])
                    yield NormalizedItem(
                        item_type=item_type, category="Avis", timestamp=parse_date(p["date"]),
                        title=f"{rating}/5" if rating else "Avis", content=_known(p["text"]),
                        author=_known(p["username"]) if item_type == REVIEW_RECEIVED_TYPE else None,
                        fields=_fields([(label, _known(p["username"])), ("Note", f"{rating}/5" if rating else None)]),
                    )

    # -- user_preferences/, sessions/ ------------------------------------------------

    def _saved_searches(self, base: Path) -> Iterator[NormalizedItem]:
        page = _page(base, "user_preferences")
        if page is None:
            return
        for entry in page.xpath("//*[@itemprop='search_title']/.."):
            title = _known(_prop(entry, "search_title"))
            if title:
                yield NormalizedItem(item_type=SAVED_SEARCH_TYPE, category="Recherches", title=title,
                                     fields=_fields([("Filtres", _known(_prop(entry, "search_filters")))]))

    def _logins(self, base: Path) -> Iterator[NormalizedItem]:
        page = _page(base, "sessions")
        if page is None:
            return
        for cell in page.find_class("cell"):
            p = _props(cell, ("ip_address", "country_code", "session_start", "session_end"))
            if p["session_start"] is None:
                continue
            yield NormalizedItem(
                item_type="login", category="Connexions", timestamp=parse_date(p["session_start"]),
                title="Connexion",
                fields=_fields([("Fin", _clean(p["session_end"])), ("Adresse IP", _known(p["ip_address"])),
                                ("Pays", _known(p["country_code"]))]),
            )

    # -- messages/ ----------------------------------------------------------------

    def _messages(self, base: Path, root: Path, prefix: str, owner: str) -> Iterator[NormalizedItem]:
        page = _page(base, "messages")
        if page is None:
            return
        for cell in page.find_class("cell"):
            other = _known(_prop(cell, "opposite_login"))
            subject = _clean(_prop(cell, "subject"))
            if other is None and subject is None:
                continue
            context = " · ".join(part for part in (other, subject) if part)
            props = cell.xpath(".//*[@itemprop]")
            started = next((parse_date(_value(e)) for e in props if e.get("itemprop") == "date"), None)
            yield NormalizedItem(
                item_type=CONVERSATION_TYPE, category="Conversations", timestamp=started, title=subject,
                context=context,
                fields=_fields([("Avec", other), ("Messages système", _known(_prop(cell, "system_message_count")))]),
            )
            # A message is a run of itemprops: sender, message_body, then its
            # date and photos, until the next sender.
            message: Optional[Dict] = None
            for element in props:
                name = element.get("itemprop")
                if name == "sender":
                    if message:
                        yield self._message(message, context, owner)
                    message = {"sender": _value(element), "body": None, "date": None, "media": []}
                elif message is None:
                    continue
                elif name == "message_body":
                    message["body"] = _clean(element.text_content())
                elif name == "date":
                    message["date"] = parse_date(_value(element))
                elif name == "photo":
                    media = _media(base, "messages", _value(element), prefix)
                    if media:
                        message["media"].append(media)
            if message:
                yield self._message(message, context, owner)

    @staticmethod
    def _message(message: Dict, context: str, owner: str) -> NormalizedItem:
        sender = _clean(message["sender"])
        return NormalizedItem(
            item_type="message", category="Messages", timestamp=message["date"],
            content=message["body"] or ("[Photo]" if message["media"] else None),
            author=owner if sender == OWNER_SIGNATURE else sender,
            context=context, media=message["media"],
        )
