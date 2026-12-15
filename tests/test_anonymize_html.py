"""The anonymizer on HTML pages (Vinted's export is only HTML): the page keeps
its tags, its labels (column names, titles) and the links between its files,
every other piece of text and attribute is replaced."""
import os
import sys
import zipfile

import lxml.html

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import anonymize  # noqa: E402

PAGE = """<!DOCTYPE html>
<html lang="fr">
<head><meta charset="utf-8"><title>Commandes</title>
<meta name="author" content="Jeanne Vraie">
<script>var user = {"email": "jeanne.vraie@example.org"};</script>
<!-- export de Jeanne Vraie -->
</head>
<body>
<h1>Mes commandes</h1>
<table class="orders">
  <thead><tr><th>Date</th><th>Article</th><th>Prix</th><th>Vendeur</th><th>Transaction</th></tr></thead>
  <tbody>
    <tr><td>2024-03-12 14:33:00 +0100</td><td>Robe rouge en lin taille 38</td><td>12,50 €</td>
        <td><a href="https://www.vinted.fr/member/123456-jeanne">jeanne_vraie</a></td><td>4091021417</td></tr>
    <tr><td>25/12/2023</td><td>Manteau</td><td>€1 234.00</td>
        <td>jeanne.vraie@example.org</td><td><a href="../invoices/pdfs/4091021417.pdf">facture</a></td></tr>
  </tbody>
</table>
<div itemscope><span itemprop="title">Robe rouge</span><meta itemprop="price" content="12.50"></div>
<dl><dt>Adresse</dt><dd>12 rue des Vraies Gens, 75011 Paris</dd><dt>Année</dt><dd>2024</dd></dl>
<img src="photos/7631536763/06_013a8_KMCPDdWVgB1J7Ryac55Qx96k.webp" alt="Ma robe rouge">
</body></html>
"""


def _anonymize(tmp_path, text=PAGE, name="orders/index.html"):
    root = tmp_path / "export"
    page = root / name
    page.parent.mkdir(parents=True)
    page.write_text(text, encoding="utf-8")
    dest = tmp_path / "out.zip"
    failures = anonymize.anonymize_export(root, dest)
    with zipfile.ZipFile(dest) as zf:
        return zf.read(name).decode("utf-8"), failures


def test_personal_text_and_attributes_are_replaced(tmp_path):
    out, failures = _anonymize(tmp_path)
    assert failures == []
    for real in ("Jeanne Vraie", "jeanne_vraie", "jeanne.vraie@example.org", "Robe rouge", "12,50",
                 "1 234.00", "4091021417</td>", "123456-jeanne", "Vraies Gens", "2024-03-12", "25/12/2023",
                 "Ma robe rouge"):
        assert real not in out, real


def test_layout_and_labels_are_kept(tmp_path):
    out, _ = _anonymize(tmp_path)
    doc = lxml.html.fromstring(out.encode("utf-8"))
    assert out.startswith("<!DOCTYPE html>")
    assert doc.findtext(".//title") == "Commandes"
    assert doc.findtext(".//h1") == "Mes commandes"
    assert [th.text for th in doc.iter("th")] == ["Date", "Article", "Prix", "Vendeur", "Transaction"]
    assert [dt.text for dt in doc.iter("dt")] == ["Adresse", "Année"]
    assert doc.find(".//table").get("class") == "orders"
    # Microdata names are the fields' keys: kept, their values replaced.
    assert [e.get("itemprop") for e in doc.iter() if e.get("itemprop")] == ["title", "price"]
    assert doc.find(".//meta[@itemprop='price']").get("content") != "12.50"
    assert len(doc.findall(".//tbody/tr")) == 2
    assert all(len(tr.findall("td")) == 5 for tr in doc.findall(".//tbody/tr"))


def test_values_keep_their_shape(tmp_path):
    out, _ = _anonymize(tmp_path)
    doc = lxml.html.fromstring(out.encode("utf-8"))
    first, second = [[td.text_content().strip() for td in tr.findall("td")] for tr in doc.findall(".//tbody/tr")]
    assert anonymize._HTML_ISO_DATE_RE.match(first[0]) and first[0].endswith(":00 +0100") and "T" not in first[0]
    assert anonymize._HTML_FR_DATE_RE.match(second[0])
    assert first[2].endswith(" €") and "," in first[2]
    assert second[2].startswith("€") and anonymize.re.match(r"^€\d{1,3}( \d{3})*\.\d{2}$", second[2])
    assert first[4].isdigit() and len(first[4]) >= 10
    assert "@" in second[3]
    assert doc.findall(".//dd")[1].text.isdigit()


def test_links_between_files_still_resolve(tmp_path):
    out, _ = _anonymize(tmp_path)
    doc = lxml.html.fromstring(out.encode("utf-8"))
    assert doc.find(".//img").get("src") == "photos/7631536763/06_013a8_KMCPDdWVgB1J7Ryac55Qx96k.webp"
    links = [a.get("href") for a in doc.iter("a")]
    assert links[1] == "../invoices/pdfs/4091021417.pdf"
    assert links[0].startswith("http") and "jeanne" not in links[0]


def test_scripts_and_comments_are_emptied(tmp_path):
    out, _ = _anonymize(tmp_path)
    assert "<script></script>" in out
    assert "<!---->" in out


def test_the_same_value_gets_the_same_replacement(tmp_path):
    page = "<html><body><p>jeanne.vraie@example.org</p><p>jeanne.vraie@example.org</p></body></html>"
    out, _ = _anonymize(tmp_path, page)
    first, second = [p.text for p in lxml.html.fromstring(out.encode("utf-8")).iter("p")]
    assert first == second != "jeanne.vraie@example.org"


def test_dates_keep_their_exact_shape():
    anonymizer = anonymize.Anonymizer(anonymize.PathAnonymizer(anonymize.Faker("fr_FR")))
    for real in ("2024-03-12", "2024-03-12 14:33:00 +0100", "2024-11-10T18:15:27.000Z", "2024-03-12 14:33 UTC"):
        fake = anonymize._html_value(anonymizer, real)
        assert fake != real
        assert anonymize.re.sub(r"\d", "9", fake) == anonymize.re.sub(r"\d", "9", real)


def test_amounts_keep_their_decimals_and_currency():
    anonymizer = anonymize.Anonymizer(anonymize.PathAnonymizer(anonymize.Faker("fr_FR")))
    assert anonymize.re.fullmatch(r"\d+\.\d EUR", anonymize._html_value(anonymizer, "4.5 EUR"))
    assert anonymize.re.fullmatch(r"\d+,\d\d €", anonymize._html_value(anonymizer, "12,50 €"))
    # Digits and dots that are no amount (an IP address) become text.
    assert not anonymize._html_value(anonymizer, "81.250.12.34")[0].isdigit()


def test_an_empty_page_stays_empty(tmp_path):
    out, failures = _anonymize(tmp_path, "")
    assert out == "" and failures == []
