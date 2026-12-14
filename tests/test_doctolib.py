import json
import sys
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import anonymize, dedup, importers, platforms, stats  # noqa: E402
from app.importers import doctolib  # noqa: E402

APPOINTMENT_HEADER = "start_date,end_date,hcp_first_name,hcp_last_name,status,visit_motive_name,speciality_name"
IDENTITY_HEADER = ("creation_date,first_name,last_name,gender,birth_name,birthdate,place_of_birth,address,city,"
                   "zipcode,phone_number,email")

# A made-up export in the shape of a real one: one private_data_export_<id>
# folder, a patient_<id> folder per profile. Every person, place and date
# below is invented.
ROOT = "private_data_export_1000001"
FILES = {
    f"{ROOT}/account.csv": "\n".join([
        "first_name,last_name,birthdate,phone_number,email,country,language",
        "Jane,Doe,1990-01-15,+15550100,jane@example.invalid,fr,fr",
    ]),
    f"{ROOT}/consents.csv": "\n".join([
        "consent_name,consent_status,subject_type,subject_id,country",
        "product_improvements,declined,account,1000001,",
        "personalised_services,accepted,account,1000001,",
        "health_recommendations,accepted,patient,2000002,FR",
        "some_new_consent,never_answered,account,1000001,",
    ]),
    f"{ROOT}/logs.csv": "\n".join([
        "@timestamp,account_id,source.ip,ssid,user_agent.original,url.path",
        # Newest first, as in the export. Two visits on the phone (the second
        # more than half an hour after the first), one in a browser.
        "2022-03-02T18:00:10.000Z,1000001,192.0.2.7,sess-phone,"
        "react-native/android/9.1.0/16/codename/MODEL123/ota/0,/patient_appointments/v*/homepage",
        "2022-03-02T09:05:00.000Z,1000001,192.0.2.7,sess-phone,"
        "react-native/android/9.1.0/16/codename/MODEL123/ota/0,/account/v*/profile_favorites",
        "2022-03-02T09:00:00.000Z,1000001,192.0.2.8,sess-phone,"
        "react-native/android/9.0.0/16/codename/MODEL123,/appointments/eyJTOKENtoken*abc*--def",
        "2022-03-01T20:00:00.500Z,1000001,198.51.100.4,sess-web,"
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36,/kinesitherapeute/springfield",
    ]),
    # The holder: Jane, born on the account's birth date.
    f"{ROOT}/patient_2000002/online_identity.csv": "\n".join([
        IDENTITY_HEADER,
        "2021-01-10 10:00:00 +0100,Jane,Doe,female,Doe,1990-01-15,Springfield (00),1 Example Street,Springfield,"
        "12345,+15550100,jane@example.invalid",
    ]),
    f"{ROOT}/patient_2000002/appointments.csv": "\n".join([
        APPOINTMENT_HEADER,
        # Newest first, a future one at the end, as in the export.
        "2022-06-10 14:45:00 +0200,2022-06-10 15:00:00 +0200,Alex,Brightwater,done,"
        "Consultation générale,Médecin généraliste",
        "2022-05-04 10:00:00 +0200,2022-05-04 10:15:00 +0200,Alex,BRIGHTWATER ,confirmed,"
        "Suivi en vidéo,Médecin généraliste",
        "2022-04-02 09:00:00 +0200,2022-04-02 10:00:00 +0200,Sam,LE GRAND,waiting,Bilan du sportif,Ostéopathe",
        "2022-03-03 11:30:00 +0100,2022-03-03 11:45:00 +0100,Alex,Brightwater,no_show_but_ok,,Médecin généraliste",
        "2022-02-01 17:00:00 +0100,2022-02-01 17:45:00 +0100,,,confirmed,Examen de la vue,Opticien",
        "2022-01-20 12:00:00 +0100,2022-01-20 12:10:00 +0100,Sam,Le Grand,canceled,Bilan du sportif,Ostéopathe",
        "2099-01-12 13:00:00 +0100,2099-01-12 13:30:00 +0100,Robin,Petit,confirmed,,Diététicien",
    ]),
    f"{ROOT}/patient_2000002/health_profile.json": json.dumps({
        "allergyIntolerances": [{"id": "a-1", "code": {"text": "Pollen"}, "recordedDate": "2021-05-01"}],
        "biologicalSex": "F", "birthDate": "1990-01-15", "conditions": [], "id": "profile-1",
        "medicationStatements": [], "vaccinations": [],
    }),
    f"{ROOT}/patient_2000002/health_reminders.json": json.dumps({"data": [
        {"health_reminder_id": "rem-1", "health_reminder_title": "Prenez soin de vos dents",
         "completion_reason": None, "completed_at": None, "deleted_at": None},
        {"health_reminder_id": "rem-2", "health_reminder_title": "Prenez soin de vos dents",
         "completion_reason": "Rendez-vous pris", "completed_at": "2022-02-07T10:20:30.25Z", "deleted_at": None},
    ]}),
    # A relative: a child the holder books for.
    f"{ROOT}/patient_3000003/online_identity.csv": "\n".join([
        IDENTITY_HEADER,
        "2021-06-01 22:00:00 +0200,Kim,Doe,male,Doe,2028-12-01,Springfield (00),1 Example Street,Springfield,"
        "12345,+15550100,jane@example.invalid",
    ]),
    f"{ROOT}/patient_3000003/appointments.csv": "\n".join([
        APPOINTMENT_HEADER,
        "2022-04-24 12:00:00 +0200,2022-04-24 12:15:00 +0200,Lou,Bernard,done,"
        "Première consultation enfant,Dermatologue et vénérologue",
    ]),
    f"{ROOT}/patient_3000003/health_profile.json": json.dumps({"biologicalSex": "M", "conditions": []}),
    # A profile with no appointment at all.
    f"{ROOT}/patient_4000004/online_identity.csv": "\n".join([
        IDENTITY_HEADER,
        "2021-02-01 10:00:00 +0100,Max,Roe,male,,1991-06-01,Springfield (00),,,,+15550101,max@example.invalid",
    ]),
    f"{ROOT}/patient_4000004/appointments.csv": APPOINTMENT_HEADER,
}

NOW = datetime(2031, 1, 1)


def write_export(root: Path) -> Path:
    for rel, content in FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content + "\n", encoding="utf-8")
    return root


@pytest.fixture()
def export(tmp_path):
    return write_export(tmp_path / "export")


@pytest.fixture()
def items(export):
    return list(doctolib.DoctolibImporter().parse(export))


def by_type(items, item_type):
    return [item for item in items if item.item_type == item_type]


def _rows(items):
    return [(i, item.timestamp, item.item_type, item.context, item.content, json.dumps(item.fields))
            for i, item in enumerate(items)]


def test_detected_as_doctolib(export, tmp_path):
    assert importers.detect(export).key == "doctolib"
    other = tmp_path / "not-doctolib"
    other.mkdir()
    (other / "appointments.csv").write_text("date,title\n2022-01-01,x\n", encoding="utf-8")
    (other / "logs.csv").write_text("timestamp,message\n", encoding="utf-8")
    assert not doctolib.DoctolibImporter().detect(other)


def test_what_is_read(items):
    assert Counter(i.item_type for i in items) == Counter({
        "doctolib_appointment": 8, "doctolib_patient": 3, "doctolib_health_reminder": 2,
        "doctolib_health_record": 1, "doctolib_consent": 4, "doctolib_visit": 3,
    })
    # The account's identity and the profiles' contact details are left out.
    text = json.dumps([[i.title, i.content, i.author, i.fields, i.raw] for i in items], ensure_ascii=False)
    for private in ("jane@example.invalid", "+15550100", "1 Example Street", "Springfield", "12345"):
        assert private not in text
    # A log line's URL is reduced to its section: no token, no town searched.
    assert "eyJ" not in text and "springfield" not in text


def test_appointments(items):
    appointments = sorted(by_type(items, "doctolib_appointment"), key=lambda i: i.timestamp)
    first = next(a for a in appointments if a.fields.get("Statut") == "Honoré" and a.fields["Patient"] == "Jane")
    # Dated in UTC; the wall-clock time stays in "Début".
    assert first.timestamp == datetime(2022, 6, 10, 12, 45)
    assert first.fields["Début"] == "10/06/2022 14:45" and first.fields["Durée"] == "15 min"
    assert first.title == "Consultation générale" and first.content == "Médecin généraliste"
    assert first.author == "Alex Brightwater" and first.fields["Praticien"] == "Alex Brightwater"
    # A name in capitals, with a trailing space, is the same practitioner.
    assert {a.fields["Praticien"] for a in appointments} >= {"Alex Brightwater", "Sam Le Grand"}
    assert "Alex MARTIN" not in {a.fields["Praticien"] for a in appointments}
    video = next(a for a in appointments if "vidéo" in a.title)
    assert video.fields["Téléconsultation"] == "Oui" and video.fields["Statut"] == "Confirmé"
    # No practitioner named: known by the specialty.
    optician = next(a for a in appointments if a.content == "Opticien")
    assert optician.author == "Opticien" and optician.fields["Praticien"] == "Opticien"
    statuses = Counter(a.fields["Statut"] for a in appointments)
    assert statuses["Absence excusée"] == 1 and statuses["Annulé"] == 1
    assert statuses["Arrivé en salle d'attente"] == 1
    kid = next(a for a in appointments if a.fields["Patient"] == "Kim")
    assert kid.content == "Dermatologue et vénérologue"
    assert len({a.context for a in appointments}) == len(appointments)


def test_profiles_reminders_records_and_consents(items):
    profiles = {p.fields["Prénom"]: p for p in by_type(items, "doctolib_patient")}
    assert profiles["Jane"].fields["Profil"] == "Titulaire du compte"
    assert profiles["Kim"].fields["Profil"] == "Proche" and profiles["Max"].fields["Profil"] == "Proche"
    assert profiles["Jane"].fields["Né(e) le"] == "15/01/1990" and profiles["Kim"].fields["Sexe"] == "Homme"
    assert profiles["Jane"].timestamp == datetime(2021, 1, 10, 9, 0)

    todo, done = sorted(by_type(items, "doctolib_health_reminder"), key=lambda r: r.timestamp is not None)
    assert todo.timestamp is None and todo.fields["Statut"] == "À faire"
    assert done.timestamp == datetime(2022, 2, 7, 10, 20, 30, 250000)
    assert done.fields["Statut"] == "Fait" and done.fields["Fait parce que"] == "Rendez-vous pris"

    (record,) = by_type(items, "doctolib_health_record")
    assert record.title == "Pollen" and record.fields["Rubrique"] == "Allergie ou intolérance"
    assert record.timestamp == datetime(2021, 5, 1) and record.fields["Patient"] == "Jane"

    consents = {c.title: c for c in by_type(items, "doctolib_consent")}
    assert consents["Amélioration des produits"].fields["Réponse"] == "Refusé"
    assert consents["Amélioration des produits"].fields["Concerne"] == "Le compte"
    assert consents["Recommandations de santé"].fields["Concerne"] == "Jane"
    assert consents["Some new consent"].fields["Réponse"] == "Sans réponse"


def test_visits(items):
    visits = sorted(by_type(items, "doctolib_visit"), key=lambda v: v.timestamp)
    web, morning, evening = visits
    assert web.title == "Navigateur (Windows)" and web.fields["Requêtes"] == 1
    assert web.fields["Rubriques"] == "kinesitherapeute"
    assert morning.title == "Application Android" and morning.fields["Requêtes"] == 2
    assert morning.timestamp == datetime(2022, 3, 2, 9, 0) and morning.fields["Durée"] == "5 min"
    assert morning.fields["Adresse IP"] == "192.0.2.8, 192.0.2.7"
    assert morning.fields["Version de l'application"] == "9.1.0"
    assert morning.fields["Rubriques"] == "account, appointments"
    assert evening.fields["Rubriques"] == "patient_appointments"
    assert "sess-phone" not in json.dumps([v.raw for v in visits])


def test_parsers():
    assert doctolib.person_name("JEAN-PAUL", "DE LA ROSE ") == "Jean-Paul De La Rose"
    assert doctolib.person_name("Hélène", "Dupont") == "Hélène Dupont"
    assert doctolib.person_name(None, "") is None
    assert doctolib.status_label("no_show_but_ok") == "Absence excusée"
    assert doctolib.status_label("rescheduled") == "Rescheduled"
    assert doctolib.status_label("Calme beau.") is None  # an anonymized copy's sentence
    assert doctolib.device_label("react-native/ios/9.0.0/17/x") == ("Application iOS", "9.0.0")
    assert doctolib.url_section("/availabilities.json") == "availabilities.json"
    assert doctolib.url_section("/eyJTOKEN/x") is None
    assert doctolib.anonymize_url("/appointments/eyJTOKEN--abc/v*/consents_settings/town") == \
        "/appointments/x/v*/consents_settings/x"


def test_wiring(items):
    keys = [v.key for v in platforms.available_views(["doctolib_appointment"])]
    assert "appointments" in keys and "purchases" not in keys
    assert platforms.get("doctolib").label == "Doctolib" and platforms.is_supported("doctolib")
    assert "doctolib_appointment" in dedup.VOLATILE_FIELDS
    assert "doctolib_health_reminder" in dedup.VOLATILE_TIMESTAMP_TYPES


def test_appointment_dashboard(items):
    rows = _rows(by_type(items, "doctolib_appointment"))
    d = stats.build_appointment_dashboard(rows, "year", NOW)
    # Held: done, confirmed (twice), waiting -- for Jane -- and Kim's one.
    assert (d["held"], d["upcoming_count"], d["missed"], d["canceled"]) == (5, 1, 1, 1)
    assert d["total_minutes"] == 15 + 15 + 60 + 45 + 15
    assert d["practitioners"] == 4 and d["specialties"] == 4 and d["patients"] == 2
    assert [s["label"] for s in d["series"]] == ["Jane", "Kim"] and d["series"][0]["data"] == [4]
    (upcoming,) = d["upcoming"]
    assert upcoming["fields"]["Praticien"] == "Robin Petit"
    # Seen from before the future one, nothing else changes.
    assert stats.build_appointment_dashboard(rows, "year", datetime(2100, 1, 1))["held"] == 6

    ranking = stats.build_appointment_ranking(rows, "practitioner", NOW)
    assert [(e["label"], e["count"]) for e in ranking][:2] == [("Alex Brightwater", 2), ("Lou Bernard", 1)]
    assert [e["label"] for e in stats.build_appointment_ranking(rows, "patient", NOW)] == ["Jane", "Kim"]

    ids = stats.select_appointments(rows, NOW, "specialty", "médecin généraliste")
    assert len(ids) == 2  # held only: the missed one is not
    assert len(stats.select_appointments(rows, NOW, state="missed")) == 1
    assert len(stats.select_appointments(rows, NOW, state="upcoming")) == 1
    assert len(stats.select_appointments(rows, NOW, "patient", "Kim", date_from=datetime(2022, 1, 1),
                                         date_to=datetime(2022, 12, 31, 23, 59, 59))) == 1


def test_anonymized_copy_keeps_its_shape_and_imports_the_same(export, tmp_path):
    dest = tmp_path / "anon.zip"
    assert anonymize.anonymize_export(export, dest, source_key="doctolib") == []
    with zipfile.ZipFile(dest) as zf:
        names = zf.namelist()
        everything = "\n".join(zf.read(name).decode("utf-8") for name in names)
        out = tmp_path / "anon"
        zf.extractall(out)
    for real in ("Jane", "Brightwater", "Le Grand", "MODEL123", "192.0.2.7", "sess-phone", "jane@example.invalid",
                 "+15550100", "Springfield", "eyJ", "1000001", "2000002", "Pollen", "Prenez soin"):
        assert real not in everything, real
    assert not any("2000002" in name or "1000001" in name for name in names)
    for vocabulary in ("no_show_but_ok", "Médecin généraliste", "Dermatologue et vénérologue", "declined",
                       "product_improvements", "react-native/android/9.1.0", "patient_appointments"):
        assert vocabulary in everything, vocabulary

    assert importers.detect(out).key == "doctolib"
    again = list(doctolib.DoctolibImporter().parse(out))
    original = list(doctolib.DoctolibImporter().parse(write_export(tmp_path / "again")))
    assert Counter(i.item_type for i in again) == Counter(i.item_type for i in original)
    appointments = by_type(again, "doctolib_appointment")
    # One practitioner is still one fake practitioner; the profile ids still
    # tie a consent to its profile.
    assert len({a.fields["Praticien"] for a in appointments}) == \
        len({a.fields["Praticien"] for a in by_type(original, "doctolib_appointment")})
    assert Counter(a.fields["Statut"] for a in appointments) == \
        Counter(a.fields["Statut"] for a in by_type(original, "doctolib_appointment"))
    consents = by_type(again, "doctolib_consent")
    assert sum(c.fields["Concerne"] not in ("Le compte", "Un profil") for c in consents) == 1
    assert len(by_type(again, "doctolib_visit")) == 3


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from app import processing
    from app.database import Base, SessionLocal, engine
    from app.main import app
    from app.models import ImportBatch, ImportStatus

    root = write_export(tmp_path_factory.mktemp("doctolib-export"))
    Base.metadata.create_all(engine)
    db = SessionLocal()
    batch = ImportBatch(original_filename="doctolib.zip", status=ImportStatus.parsing)
    db.add(batch)
    db.commit()
    processing._detect_and_parse(db, batch, root)
    db.close()
    with TestClient(app) as c:
        yield c


def test_pages_render(client):
    for path in ("/p/doctolib", "/p/doctolib/appointments", "/p/doctolib/appointments?granularity=month",
                 "/p/doctolib/activity", "/browse?source=doctolib"):
        response = client.get(path)
        assert response.status_code == 200, path
    page = client.get("/p/doctolib/appointments").text
    assert "Par spécialité" in page and "Par patient" in page and "Robin Petit" in page
    assert "Prochains rendez-vous" in page
    panel = client.get("/p/doctolib/appointments/panel", params={"by": "practitioner", "value": "Alex Brightwater"}).text
    assert "Consultation générale" in panel and "Examen de la vue" not in panel
    missed = client.get("/p/doctolib/appointments/panel", params={"state": "missed"}).text
    assert "Médecin généraliste" in missed and "Ostéopathe" not in missed
