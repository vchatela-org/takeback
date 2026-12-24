"""Cross-import deduplication, so a platform can be imported again every year
and still be viewed as one continuous history.

Every export of a platform (Amazon "Request My Data", Facebook/Instagram
"Download your information", Google Takeout) carries the account's WHOLE
history up to the export date, not just what changed since the previous
one. Merging two yearly Amazon exports naively would count every older order
twice -- so each item gets a `fingerprint`, and among the items of one source
sharing a fingerprint exactly one is kept by the platform views
(`is_duplicate` False), the copy from the most recent import.

The fingerprint is computed from the stored, normalized columns (not
`raw_json`): a later export can add CSV columns or JSON keys the importer
doesn't map, which would make the raw fragment differ for the very same
order. Field values that legitimately change between two exports of the same
record (an order's status, a Keep note's "pinned" flag) are left out, so the
record isn't counted once per status it went through -- those are listed per
item type in VOLATILE_FIELDS, and per source where the same item type is
exported differently by two platforms (see VOLATILE_FIELDS_BY_SOURCE).

Two rows of ONE import can be genuinely identical (the same product twice in
one order, on two lines): they get an occurrence suffix (":2", ":3"...) so
they stay distinct from each other, while still matching the same two rows of
another import. The number of copies kept is therefore the most any single
import holds, never the sum across imports.
"""
import hashlib
import json
import logging
from typing import Iterable, Optional

from sqlalchemy import bindparam, func, or_, text, update
from sqlalchemy.orm import Session

from app.models import ImportBatch, ImportStatus, Item

logger = logging.getLogger(__name__)

# Raise it with any change below that gives a stored item another fingerprint
# (a type or a field added to these tables, an importer's id moved): the
# fingerprints start with it, and backfill() recomputes those of an older
# version at the next start -- a new export would otherwise match none of them.
SIGNATURE_VERSION = 2
_VERSION_PREFIX = f"{SIGNATURE_VERSION}-"

_VINTED_ORDER = ("Statut", "Dernière mise à jour", "Vendeur", "Acheteur", "Porte-monnaie Vinted",
                 "Mode de paiement", "Rôle")

# item_type -> field labels left out of the fingerprint (see module docstring).
VOLATILE_FIELDS = {
    "order_item": ("Statut", "Expédié le"),
    "digital_order": ("Statut",),
    "audible_order": ("Statut",),
    # The purchase date comes from the order history, which can be asked for
    # without the returns, or the returns without it.
    "return": ("Date de remboursement", "Date d'achat"),
    "return_status": ("Résolution", "Date de remboursement", "Date d'achat"),
    # Kindle: a book's right revoked (refund, loan ended), a document deleted,
    # a device's family named by a later session, a book by a later file.
    "kindle_book": ("Statut", "Origine"),
    "kindle_document": ("Supprimé",),
    "reading_session": ("Appareil",),
    "kindle_highlight": ("Appareil", "Livre"),
    "kindle_note": ("Appareil", "Livre"),
    "kindle_bookmark": ("Appareil", "Livre"),
    # A gift card gets spent, an address used or edited again, a credit used.
    "gift_card": ("Solde restant", "Statut"),
    "saved_address": ("Active", "Dernière commande", "Modifiée le"),
    "audible_credit": ("Crédits", "Valeur", "Statut"),
    # Google: the music library and the videos played name a song or a video,
    # and both grow (app/importers/google_takeout.py).
    "music_played": ("Album", "Artiste", "Chaîne"),
    "playlist_entry": ("Artiste", "Chaîne"),
    "youtube_comment": ("Vidéo",),
    # Discord: a game is played again, a server gains channels.
    "discord_game": ("Temps de jeu (min)", "Dont acheté sur Discord (min)"),
    "discord_server": ("Salons", "Propriétaire", "Langue"),
    "keep_note": ("Épinglé", "Archivé", "Corbeille"),
    # LinkedIn: a connection changes jobs, an endorsement gets accepted, a
    # position gets an end date or a reworded description.
    "connection": ("Entreprise", "Poste", "E-mail"),
    "member_follow": ("Statut",),
    "hashtag_follow": ("Statut", "Modifié le"),
    "position": ("Fin", "Lieu", "Description"),
    "volunteering": ("Fin", "Description"),
    "education": ("Notes", "Activités"),
    "certification": ("Expire", "Lien"),
    "endorsement_received": ("Statut",),
    "endorsement_given": ("Statut",),
    "recommendation_received": ("Statut",),
    "recommendation_given": ("Statut",),
    "event": ("Statut",),
    "learning_course": ("Terminé le", "Enregistré", "Notes"),
    "message": ("Dossier", "Adresse IP", "Réaction de"),
    # A Reddit post or comment can still be awarded after the export, and
    # only what was written lately comes with its IP address.
    "post": ("Visibilité", "Récompenses", "Adresse IP"),
    "comment": ("Récompenses", "Adresse IP"),
    # Reddit: a vote changed or withdrawn, an announcement read since.
    "post_vote": ("Vote",),
    "comment_vote": ("Vote",),
    "announcement": ("Lue le",),
    # LinkedIn recomputes its inferred scores every week.
    "credibility_score": ("Score", "Calculé le", "Historique"),
    "inference": ("Valeur", "Description"),
    # Zalando: an order placed months ago turns "Fermé" into "Retour partiel"
    # once something is sent back, and the returned line's own state with it.
    # A parcel gets its carrier and number once sent. The price, the size, the
    # article reference and the seller are fixed when the order is placed, so
    # they stay in the fingerprint -- two same-named lines differing by size
    # must stay distinct.
    "zalando_order": ("Statut", "État de l'article", "Expédié par", "Suivi"),
    # AliExpress: a line in delivery is received, closed or disputed by the
    # next export -- its state and closing move, the amount paid does not.
    "aliexpress_order": ("Statut", "Clôture", "Clôturée le"),
    "aliexpress_unpaid_order": ("Statut", "Clôture", "Clôturée le"),
    # Netflix: only a title's latest view carries its latest position, every
    # earlier one reads "Not latest view" -- which one that is moves with every
    # new view. A billing row's next billing date and status move with the
    # following charge; a device keeps being used, or gets deactivated.
    "netflix_view": ("Dernière position",),
    "netflix_payment": ("Statut", "Prochaine facturation"),
    "netflix_billing_event": ("Statut", "Prochaine facturation"),
    "netflix_device": ("Dernier visionnage", "Désactivé le"),
    "netflix_subscription": ("Fermé le", "Résiliation par l'abonné"),
    # Booking.com: a booking can be cancelled after an export, a trip grows a
    # stay, a review written later names the city, a property answers a
    # request (app/importers/booking.py).
    "booking_stay": ("Statut", "Annulée", "Annulé le", "Voyage", "Ville", "Pays", "Code pays", "Adresse",
                     "Conditions d'annulation", "Message à l'établissement", "Demande spéciale"),
    # The stay a review is matched to, and its country, come from the stays.
    "booking_review": ("Séjour", "Pays"),
    # Airbnb: a reservation can be cancelled (and refunded) after an export,
    # a trip grows a stay, a later search places it (app/importers/airbnb.py).
    "airbnb_stay": ("Statut", "Annulée", "Annulé le", "Voyage", "Ville", "Pays", "Code pays", "Lieu d'après",
                    "Montant", "Remboursé", "Prix par nuit", "Message à l'hôte"),
    # What these are matched to, and their status, come from the stays.
    "airbnb_payment": ("Statut", "Ville", "Arrivée", "Nuits", "Logement", "Tentatives refusées",
                       "Mode de paiement"),
    "airbnb_review": ("Séjour", "Ville", "Pays"),
    # Vinted: an order in progress is finalised or cancelled by the next
    # export (and moves from one type to the other with it: TYPE_FAMILIES),
    # which also names the other member on the newest orders only; a listing
    # gains views and favourites.
    "vinted_purchase": _VINTED_ORDER,
    "vinted_sale": _VINTED_ORDER,
    "vinted_cancelled_order": _VINTED_ORDER,
    "vinted_listing": ("Vues", "Favoris", "État"),
    "vinted_conversation": ("Messages système",),
    "airbnb_review_received": ("Séjour", "Logement"),
    # Doctolib: a later export can close, cancel or mark missed an
    # appointment, and lengthen or shorten it; a reminder gets done or
    # deleted; a consent answered; a visit cut by the export grows
    # (app/importers/doctolib.py).
    "doctolib_appointment": ("Statut", "Durée"),
    "doctolib_health_reminder": ("Statut", "Fait parce que", "Fait le", "Supprimé le"),
    "doctolib_consent": ("Réponse",),
    "doctolib_visit": ("Adresse IP", "Requêtes", "Durée", "Rubriques", "Version de l'application"),
}
# Item types dated by their latest occurrence rather than their creation (a
# LinkedIn Learning course is dated by its last viewing): that date moves
# from one export to the next, so it stays out of the fingerprint too.
# A Doctolib reminder is dated by when it was done or deleted, if ever; a
# Discord game by its last session, a server by a telemetry event Discord
# stops exporting; an Audible credit by its use, by its issue until then.
VOLATILE_TIMESTAMP_TYPES = {
    "learning_course", "doctolib_health_reminder", "discord_game", "discord_server", "audible_credit",
}

# item_type -> columns left out of the fingerprint, for what an importer
# writes there out of something other than the record itself.
_KINDLE_COLUMNS = ("content", "author", "context")
_KINDLE_ANNOTATIONS = {"kindle_highlight", "kindle_note", "kindle_bookmark"}
VOLATILE_COLUMNS = {
    # A thread and its members go by the name they have when the export is
    # made: one renamed would count its every message again. The same text
    # sent to two threads in the same second is still two messages, by their
    # occurrence suffix.
    "message": ("author", "context"),
    # A book's title and author, when some file of the export names it: its
    # ASIN or document id is in the fields.
    **{item_type: _KINDLE_COLUMNS for item_type in
       ("reading_session", "kindle_finished", "kindle_highlight", "kindle_note", "kindle_bookmark",
        "kindle_book", "kindle_document")},
    "audible_credit": ("context",),
    "music_played": ("author",),
    "playlist_entry": ("category", "title", "author"),
    "youtube_comment": ("title",),
    # The country, known when the export lists the trip.
    "booking_stay": ("content", "author"),
}

# Item types a record moves between: one type (and no category) for the
# fingerprint, or an order cancelled since would also stay a purchase.
TYPE_FAMILIES = {
    "vinted_purchase": "vinted_order", "vinted_sale": "vinted_order", "vinted_cancelled_order": "vinted_order",
}

# "*" for a source whose records are filled in progressively: every field
# can be rewritten between two exports, and so can the title and the content
# made out of them, so only the record's identity -- the item_type, the
# timestamp and the `context` the importer puts its own id in -- is left in
# the signature.
ALL_FIELDS = "*"

# Volatility is a property of how a SOURCE writes a record as much as of the
# item type, and the same item type can be exported differently by two
# platforms: an Amazon order is complete the moment Order History lists it,
# while a Seazon order is charged when its selection window closes and the
# export keeps filling it in afterwards (tracking number at shipping, rating
# once delivered, refund once cancelled). Checked before VOLATILE_FIELDS.
VOLATILE_FIELDS_BY_SOURCE = {
    ("seazon", item_type): ALL_FIELDS for item_type in
    ("seazon_order", "seazon_refund", "order_cancelled", "meal", "subscription_plan", "notification",
     "account_log", "coupon", "profile")
}
# An AliExpress dispute gains events until it is settled (its timeline, last
# step, refunded amount): only its opening date, reason, article and checkout
# identify it. Its profile's points and level move with every order.
VOLATILE_FIELDS_BY_SOURCE.update({
    ("aliexpress", "aliexpress_dispute"): ALL_FIELDS,
    ("aliexpress", "profile"): ALL_FIELDS,
    # A Netflix profile's settings (maturity, language, autoplay) can change at
    # any time: its name and creation date identify it.
    ("netflix", "netflix_profile"): ALL_FIELDS,
    # An Uber ride can be tipped, adjusted or refunded after the export, and
    # its amount in the main currency follows the closest exchange rate the
    # export holds: the time it was requested, or an order's id, is its
    # `context`.
    **{("uber", item_type): ALL_FIELDS for item_type in
       ("uber_trip", "uber_cancellation_fee", "uber_trip_canceled", "uber_eats_order", "uber_eats_canceled")},
    # A server is renamed, a channel changes type.
    ("discord", "message"): ("Type", "Serveur"),
})

_CHUNK = 5000


def item_signature(source, item_type, category, timestamp, title, content, author, context, fields_json) -> str:
    fields = json.loads(fields_json) if fields_json else {}
    volatile = VOLATILE_FIELDS_BY_SOURCE.get((source, item_type)) or VOLATILE_FIELDS.get(item_type, ())
    columns = {"category": category, "title": title, "content": content, "author": author, "context": context}
    for column in VOLATILE_COLUMNS.get(item_type, ()):
        if column == "content" and item_type in _KINDLE_ANNOTATIONS and content != context:
            continue  # the passage or the note itself, not the book's name
        columns[column] = None
    if volatile is ALL_FIELDS:
        fields = {}
        columns.update(title=None, content=None, author=None)
    else:
        for label in volatile:
            fields.pop(label, None)
    if item_type == "playlist_entry" and fields.get("Lien"):
        # The video's id is only in its link, on music.youtube.com once the
        # library names it as a song: same video, one address.
        fields["Lien"] = fields["Lien"].replace("https://music.", "https://www.", 1)
    if item_type in VOLATILE_TIMESTAMP_TYPES:
        timestamp = None
    if item_type in TYPE_FAMILIES:
        item_type, columns["category"] = TYPE_FAMILIES[item_type], None
    payload = json.dumps(
        [item_type, columns["category"], timestamp.isoformat() if timestamp else None, columns["title"],
         columns["content"], columns["author"], columns["context"], fields],
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return _VERSION_PREFIX + hashlib.sha1(payload.encode("utf-8")).hexdigest()


def assign_fingerprints(db: Session, batch_id: int) -> None:
    """Fingerprint every item of one batch. Read in id-keyed chunks (only the
    columns the signature needs -- never raw_json) so a very large export
    doesn't have to fit in memory at once, and committed per chunk so the
    SQLite write lock is never held long enough for a concurrent request to
    give up on it. Safe to re-run on a partly fingerprinted batch: every
    fingerprint is recomputed from scratch before the occurrence suffix.

    The batch's first item is written last, with the suffixes, and that is
    left to the caller to commit (refresh_duplicates does): a stop at any
    point leaves an item backfill() finds at the next start."""
    items = Item.__table__
    # Not the ORM's bulk update: it fails when a row is gone, its batch
    # deleted or re-analyzed meanwhile.
    write = update(items).where(items.c.id == bindparam("item_id")).values(fingerprint=bindparam("signature"))
    first = None
    last_id = 0
    while True:
        rows = (
            db.query(
                Item.id, Item.source, Item.item_type, Item.category, Item.timestamp, Item.title,
                Item.content, Item.author, Item.context, Item.fields_json,
            )
            .filter(Item.batch_id == batch_id, Item.id > last_id)
            .order_by(Item.id)
            .limit(_CHUNK)
            .all()
        )
        if not rows:
            break
        values = [{"item_id": row[0], "signature": item_signature(*row[1:])} for row in rows]
        if first is None:
            first = values.pop(0)
        if values:
            db.execute(write, values)
        db.commit()
        last_id = rows[-1][0]
    if first is None:
        return
    db.execute(write, [first])

    # Occurrence suffix for rows identical within this batch -- see the
    # module docstring. Ordered by id, i.e. parse order.
    db.execute(
        text(
            "UPDATE items SET fingerprint = items.fingerprint || ':' || ranked.rn "
            "FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY fingerprint ORDER BY id) AS rn "
            "      FROM items WHERE batch_id = :batch_id) AS ranked "
            "WHERE items.id = ranked.id AND ranked.rn > 1"
        ),
        {"batch_id": batch_id},
    )


def refresh_duplicates(db: Session, source: Optional[str]) -> None:
    """Re-elect the kept copy of every fingerprint of one source: the one from
    the most recent batch. Run after any batch of that source is added,
    reanalyzed or deleted -- deleting the newest import must hand the
    visibility of its items back to the previous import's copies."""
    if not source:
        return
    db.execute(
        text("UPDATE items SET is_duplicate = NULL WHERE source = :source AND fingerprint IS NULL"),
        {"source": source},
    )
    db.execute(
        text(
            "UPDATE items SET is_duplicate = (ranked.rn > 1) "
            "FROM (SELECT id, ROW_NUMBER() OVER ("
            "        PARTITION BY fingerprint ORDER BY batch_id DESC, id DESC) AS rn "
            "      FROM items WHERE source = :source AND fingerprint IS NOT NULL) AS ranked "
            "WHERE items.id = ranked.id "
            "  AND (items.is_duplicate IS NULL OR items.is_duplicate != (ranked.rn > 1))"
        ),
        {"source": source},
    )
    db.commit()


def finalize_batch(db: Session, batch_id: int, source: str) -> None:
    assign_fingerprints(db, batch_id)
    refresh_duplicates(db, source)


def refresh_sources(db: Session, sources: Iterable[Optional[str]]) -> None:
    for source in {s for s in sources if s}:
        refresh_duplicates(db, source)


def backfill(db: Session) -> None:
    """At startup, for items imported before deduplication existed or under
    another SIGNATURE_VERSION: fingerprint every finished batch that holds
    some. Until a source is done its items keep the visibility they had. Items
    of a batch still pending/parsing are left alone -- they get theirs when
    that batch finishes."""
    batches = (
        db.query(ImportBatch.id, ImportBatch.source)
        .filter(ImportBatch.status == ImportStatus.done)
        .filter(
            db.query(Item.id)
            .filter(Item.batch_id == ImportBatch.id,
                    or_(Item.fingerprint.is_(None), Item.fingerprint.notlike(f"{_VERSION_PREFIX}%")))
            .exists()
        )
        .all()
    )
    stale_sources = {
        row[0] for row in db.query(Item.source)
        .filter(Item.fingerprint.isnot(None), Item.is_duplicate.is_(None))
        .distinct()
        .all()
    }
    if not batches and not stale_sources:
        return

    # One platform at a time, its visibility settled in the transaction that
    # ends its last batch: a restart in between resumes with what is left.
    for source in sorted({source for _, source in batches}, key=str):
        for batch_id in (batch_id for batch_id, of in batches if of == source):
            logger.info("Dedup backfill: fingerprinting batch %s (%s)", batch_id, source)
            assign_fingerprints(db, batch_id)
        refresh_duplicates(db, source)
        stale_sources.discard(source)
    refresh_sources(db, stale_sources)
    logger.info(
        "Dedup backfill done: %d batch(es), %d duplicate item(s) hidden",
        len(batches), db.query(func.count(Item.id)).filter(Item.is_duplicate.is_(True)).scalar() or 0,
    )
