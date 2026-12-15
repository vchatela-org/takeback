"""Vinted's export (app/importers/vinted.py), on invented pages shaped like the
real ones: microdata on every value, "Aucune donnée" for what Vinted withholds."""
import os
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import anonymize, importers, stats  # noqa: E402
from app.importers import vinted  # noqa: E402

HEAD = "<!DOCTYPE html><html><head><meta charset='utf-8'><title>export des données personnelles de Vinted</title></head><body>"
TAIL = "</body></html>"


def _order(purchased, status, buyer, seller, value, wallet, lines):
    items = "".join(
        f'<li itemscope><span itemprop="item_title">{title}</span>: <span itemprop="item_price">{price}</span></li>'
        for title, price in lines
    )
    return f"""<div class="cell" itemscope>
      <div class="cell-description">Commandé: <span itemprop="order_purchased">{purchased}</span></div>
      <div class="cell-description">Status: <span itemprop="status">{status}</span></div>
      <div class="cell-description">Dernière mise à jour: <span itemprop="last_updated">{purchased}</span></div>
      <div class="cell-description">Vendeur: <span itemprop="seller">{seller}</span></div>
      <div class="cell-description">Acheteur: <span itemprop="buyer">{buyer}</span></div>
      <div class="cell-description">Montant de la commande: <span itemprop="order_value">{value}</span></div>
      <div class="cell-description">Porte-monnaie Vinted: <span itemprop="wallet_amount">{wallet}</span></div>
      <ul itemprop="items" class="cell-table">{items}</ul>
    </div>"""


def _export(tmp_path):
    root = tmp_path / "export"
    pages = {
        "index.html": "<p>Ton export</p>",
        "profile/index.html": """<div class="cell" itemscope>
            <span itemprop="login">camille_test</span><span itemprop="created_on">2021-07-26</span>
            <span itemprop="user_city">Lyon</span></div>""",
        "orders/index.html": '<div class="cell"><div class="cell-header">Commandes</div></div>' + "".join([
            # Bought by card: the wallet line is an amount (0.0).
            _order("2026-01-03 14:35:24 +0100", "Commande finalisée", "Aucune donnée", "Aucune donnée",
                   "1.5 EUR", "0.0 EUR", [("Gants garçon", "1.5 EUR")]),
            # Bought from the wallet: what it paid is more than the article.
            _order("2025-11-28 10:00:00 +0100", "Commande finalisée", "Aucune donnée", "Aucune donnée",
                   "5.0 EUR", "10.3 EUR", [("Poussette", "5.0 EUR")]),
            # Two articles in one order.
            _order("2025-03-02 09:00:00 +0100", "Commande finalisée", "Aucune donnée", "Aucune donnée",
                   "7.2 EUR", "0.0 EUR", [("Lot de t-shirts", "4.0 EUR"), ("Pantalon", "3.2 EUR")]),
            # Sold: the wallet line is withheld twice.
            _order("2025-12-16 18:44:02 +0100", "Commande finalisée", "Aucune donnée", "Aucune donnée",
                   "35.0 EUR", "Aucune donnée Aucune donnée", [("Maillot Home 2023/2024", "35.0 EUR")]),
            # A sale that fell through.
            _order("2025-12-14 08:00:00 +0100", "Commande annulée", "Aucune donnée", "Aucune donnée",
                   "30.0 EUR", "Aucune donnée Aucune donnée", [("Maillot Home 2020/2021", "30.0 EUR")]),
            # The newest orders name the account: that wins over the wallet.
            _order("2026-12-14 12:00:00 +0100", "Achat effectué", "camille_test", "vendeur42",
                   "3.0 EUR", "Aucune donnée Aucune donnée", [("Chaussures enfants", "3.0 EUR")]),
        ]),
        "payouts/index.html": """<div class="cell" itemscope>
            <span itemprop="status">Terminé</span><span itemprop="amount">35.0</span>
            <span itemprop="currency">EUR</span><span itemprop="created_at">2025-12-19T10:00:00.000Z</span></div>""",
        "messages/index.html": """<div class="cell" itemscope>
            <div class="cell-header">Conversation avec <span itemprop="opposite_login">membre_test</span></div>
            <div>Sujet : <span itemprop="subject">Poussette</span></div>
            <div>Date <span itemprop="date">2025-11-28 09:00:00 +0100</span></div>
            <div>Nombre de message système : <span itemprop="system_message_count">2</span></div>
            <div class="cell-description">De : <span itemprop="sender">Toi</span></div>
            <div class="cell-description" itemprop="message_body">Bonjour, toujours dispo ?</div>
            <div class="cell-description" itemprop="date">2025-11-28 09:01:00 +0100</div>
            <div class="cell-description">De : <span itemprop="sender">Toi</span></div>
            <div class="cell-description" itemprop="message_body"></div>
            <div class="cell-description" itemprop="date">2025-11-28 09:02:00 +0100</div>
            <div><a href="photos/1/a.webp"><img src="photos/1/a.webp" itemprop="photo"></a></div>
            </div>""",
        "feedback/index.html": """<div class="cell" itemprop="feedback_received"><div class="cell-header">Reçus</div>
            <div class="cell-description" itemscope><span itemprop="username">acheteur7</span>
            <span itemprop="rating">5</span><span itemprop="date">2025-12-20 10:00:00 +0100</span>
            <span itemprop="text">Très bien, merci</span></div></div>""",
    }
    for name, body in pages.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(HEAD + body + TAIL, encoding="utf-8")
    photo = root / "messages" / "photos" / "1" / "a.webp"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(anonymize.PLACEHOLDER_MEDIA_BYTES)
    return root


def _items(root, item_type=None):
    items = list(vinted.VintedImporter().parse(root))
    return [i for i in items if item_type is None or i.item_type == item_type]


def test_detects_the_export_and_nothing_else(tmp_path):
    root = _export(tmp_path)
    assert importers.detect(root).key == "vinted"
    other = tmp_path / "other"
    (other / "orders").mkdir(parents=True)
    (other / "index.html").write_text("<title>Autre</title>", encoding="utf-8")
    (other / "orders" / "index.html").write_text("<p></p>", encoding="utf-8")
    assert not vinted.VintedImporter().detect(other)


def test_the_wallet_line_tells_a_sale_from_a_purchase(tmp_path):
    root = _export(tmp_path)
    purchases = _items(root, vinted.PURCHASE_TYPE)
    assert sorted(i.content for i in purchases) == [
        "Chaussures enfants", "Gants garçon", "Lot de t-shirts", "Pantalon", "Poussette"]
    sales = _items(root, vinted.SALE_TYPE)
    assert [i.content for i in sales] == ["Maillot Home 2023/2024"]
    assert sales[0].fields["Montant"] == "35.00 EUR" and sales[0].fields["Rôle"] == "Vente"
    cancelled = _items(root, vinted.CANCELLED_TYPE)
    assert [(i.content, i.fields["Rôle"]) for i in cancelled] == [("Maillot Home 2020/2021", "Vente")]


def test_a_purchase_costs_its_article_and_keeps_what_the_wallet_paid(tmp_path):
    by_name = {i.content: i for i in _items(_export(tmp_path), vinted.PURCHASE_TYPE)}
    pram = by_name["Poussette"].fields
    assert pram["Montant"] == "5.00 EUR"
    assert pram["Porte-monnaie Vinted"] == "10.30 EUR"
    assert pram["Mode de paiement"] == "Porte-monnaie Vinted"
    assert by_name["Gants garçon"].fields["Mode de paiement"] == "Hors porte-monnaie"
    assert "Porte-monnaie Vinted" not in by_name["Gants garçon"].fields
    # The articles of one order share its context, each at its own price.
    assert by_name["Pantalon"].context == by_name["Lot de t-shirts"].context
    assert by_name["Pantalon"].fields["Montant"] == "3.20 EUR"
    # A named seller is kept; Vinted's "Aucune donnée" is not a seller.
    assert by_name["Chaussures enfants"].fields["Vendeur"] == "vendeur42"
    assert "Vendeur" not in by_name["Gants garçon"].fields
    # Dates are in UTC, without their zone.
    assert by_name["Gants garçon"].timestamp.isoformat() == "2026-01-03T13:35:24"


def test_purchases_feed_the_achats_page(tmp_path):
    purchase = _items(_export(tmp_path), vinted.PURCHASE_TYPE)[0]
    assert vinted.PURCHASE_TYPE in stats.PURCHASE_LINE_ITEM_TYPES
    assert vinted.SALE_TYPE not in stats.PURCHASE_ITEM_TYPES
    assert stats.purchase_amount(purchase.fields) > 0
    assert stats.purchase_category(purchase.item_type, purchase.fields) in ("Porte-monnaie Vinted", "Hors porte-monnaie")
    assert stats.purchase_line_type("vinted") == vinted.PURCHASE_TYPE
    # Every list a purchase is counted from knows the type (there are two).
    assert set(stats.PURCHASE_LINE_ITEM_TYPES) <= set(stats._PURCHASE_TYPES)


def test_messages_are_the_owners_with_their_photos(tmp_path):
    root = _export(tmp_path)
    messages = _items(root, "message")
    assert [m.author for m in messages] == ["camille_test", "camille_test"]
    assert messages[0].content == "Bonjour, toujours dispo ?"
    assert messages[1].content == "[Photo]" and messages[1].media == [("messages/photos/1/a.webp", "photo")]
    assert all(m.context == "membre_test · Poussette" for m in messages)
    assert vinted.VintedImporter.sent_messages_only
    owner = _items(root, vinted.ACCOUNT_TYPE)
    assert [o.title for o in owner] == ["camille_test"]


def test_payouts_and_reviews(tmp_path):
    root = _export(tmp_path)
    payout = _items(root, vinted.PAYOUT_TYPE)[0]
    assert payout.fields["Montant"] == "35.00 EUR" and payout.timestamp.isoformat() == "2025-12-19T10:00:00"
    review = _items(root, vinted.REVIEW_RECEIVED_TYPE)[0]
    assert review.author == "acheteur7" and review.title == "5/5" and review.content == "Très bien, merci"


def test_an_anonymized_copy_imports_the_same_way(tmp_path):
    root = _export(tmp_path)
    dest = tmp_path / "anon.zip"
    assert anonymize.anonymize_export(root, dest, "vinted") == []
    copy = tmp_path / "copy"
    with zipfile.ZipFile(dest) as zf:
        zf.extractall(copy)
        text = zf.read("orders/index.html").decode("utf-8")
    for real in ("camille_test", "Gants garçon", "vendeur42"):
        assert real not in text
    assert "Aucune donnée Aucune donnée" in text and "Commande finalisée" in text

    def shape(r):
        return sorted((i.item_type, i.author == _items(r, vinted.ACCOUNT_TYPE)[0].title) for i in _items(r))
    assert shape(copy) == shape(root)
