"""Doctolib's personal data export.

Doctolib has no download button for patients: the export is asked for through
its support's contact form ("Demande liée au compte", then "I want an export
of my personal data"), and arrives by e-mail as a zip, sometimes encrypted
(AES) with a password sent separately -- the import form asks for it, and the
extraction decrypts the zip with it (app/limits.py). Inside, one `private_data_export_<account id>/` folder:

| File | Becomes |
|---|---|
| `patient_<id>/appointments.csv` | `doctolib_appointment`, one per appointment (the Rendez-vous tab) |
| `patient_<id>/online_identity.csv` | `doctolib_patient`, one per profile the account manages (its holder and the relatives added to it) |
| `patient_<id>/health_reminders.json` | `doctolib_health_reminder` (a prevention reminder: "see your dentist"...) |
| `patient_<id>/health_profile.json` | `doctolib_health_record`, one per entry of the health profile (allergy, treatment, vaccination...) |
| `consents.csv` | `doctolib_consent`, one per consent asked, for the account or for one profile |
| `logs.csv` | `doctolib_visit`: the security log's requests, grouped into visits (see below) |

The column names were read off a real export (12/2026: a few profiles,
fifty appointments, a thousand log lines). Its health profiles were all
empty, so `_health_records` reads an entry by the shapes such a
profile (FHIR-like: "allergyIntolerances", "medicationStatements"...) is
likely to have, and falls back to its plain values.

Left out on purpose: `account.csv` (the account holder's identity, read only to
tell which profile is theirs), and in a profile the address, phone, e-mail,
place and name of birth. A log line's IP address and device are kept on the
visit, as LinkedIn's logins keep theirs; its URL is reduced to the app's
section ("appointments", "account"...), never the rest of the path, which can
hold a booking token or a search's town.

Three points need a word of explanation:

* **A practitioner is named in several ways.** Doctolib writes the name the
  practitioner typed: "DUPONT", "Dupont ", "LE GRAND". A name in capitals
  is written in title case and stripped, so one practitioner is one name. A
  centre with no practitioner named (a vaccination centre, an optician's
  shop) is known by its specialty.

* **What became of an appointment.** `status` is Doctolib's: `done` (the
  practitioner closed it), `confirmed` (booked, and for a past one never
  closed: most practitioners never close theirs, so a past confirmed
  appointment counts as held), `waiting` (checked in), `no_show_but_ok` (an
  excused absence), `no_show`, and a cancellation. The status, not the item
  type, says so: a later export can turn a confirmed appointment into a
  cancelled one, and it must stay one item (`Statut` is volatile, see
  app/dedup.py). Whether it is past or to come is the tab's to say, at the
  time it is looked at.

* **Times are UTC, like everywhere in the app.** The export writes local
  times with their offset (`2030-05-04 10:00:00 +0200`); the item is dated in
  UTC, and its `Début` field keeps the wall-clock time the appointment was
  booked at, the one the patient remembers.

A visit: the log names a device session (`ssid`) that lasts months, not a
visit. Its requests are cut into visits where they are more than
VISIT_GAP_MINUTES apart, one `doctolib_visit` each, with how many requests, how
long, from which addresses and in which sections.
"""
import csv
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from app.importers.base import BaseImporter, NormalizedItem
from app.importers.registry import register

APPOINTMENT_TYPE = "doctolib_appointment"
PATIENT_TYPE = "doctolib_patient"
REMINDER_TYPE = "doctolib_health_reminder"
HEALTH_RECORD_TYPE = "doctolib_health_record"
CONSENT_TYPE = "doctolib_consent"
VISIT_TYPE = "doctolib_visit"

# The fields the Rendez-vous tab reads (app/stats.py).
PATIENT_FIELD = "Patient"
PRACTITIONER_FIELD = "Praticien"
SPECIALTY_FIELD = "Spécialité"
STATUS_FIELD = "Statut"
DURATION_FIELD = "Durée"
START_FIELD = "Début"

# Doctolib's appointment statuses, as the tab shows them.
STATUS_LABELS = {
    "done": "Honoré",
    "confirmed": "Confirmé",
    "waiting": "Arrivé en salle d'attente",
    "no_show_but_ok": "Absence excusée",
    "no_show": "Absence non excusée",
    "canceled": "Annulé",
    "cancelled": "Annulé",
    "deleted": "Annulé",
    "revoked": "Annulé",
    "unconfirmed": "Non confirmé",
}
CANCELED_STATUSES = {"Annulé"}
MISSED_STATUSES = {"Absence excusée", "Absence non excusée"}

HOLDER_LABEL = "Titulaire du compte"
RELATIVE_LABEL = "Proche"

# The health profile's lists, by what they hold.
HEALTH_SECTIONS = {
    "allergyIntolerances": "Allergie ou intolérance",
    "conditions": "Antécédent ou pathologie",
    "contraceptionHistories": "Contraception",
    "familyMemberHistories": "Antécédent familial",
    "lifestyleRiskFactors": "Mode de vie",
    "medicationStatements": "Traitement",
    "noHistoryStatements": "Aucun antécédent déclaré",
    "observations": "Mesure ou observation",
    "procedures": "Intervention",
    "vaccinations": "Vaccination",
}

CONSENT_LABELS = {
    "collect_voice_in_consultation_main": "Enregistrement de la voix en consultation (vous)",
    "collect_voice_in_consultation_relatives": "Enregistrement de la voix en consultation (vos proches)",
    "push_external_prevention": "Prévention de partenaires (notifications)",
    "email_external_prevention": "Prévention de partenaires (e-mails)",
    "direct_marketing_non_targeted": "Offres commerciales",
    "direct_marketing_targeted": "Offres commerciales ciblées",
    "push_direct_marketing_targeted": "Offres commerciales ciblées (notifications)",
    "personalised_services": "Services personnalisés",
    "telehealth_tos": "Conditions de la téléconsultation",
    "product_improvements": "Amélioration des produits",
    "email_doctolib_updates": "Nouveautés Doctolib (e-mails)",
    "push_doctolib_updates": "Nouveautés Doctolib (notifications)",
    "health_recommendations": "Recommandations de santé",
    "push_health_recommendations": "Recommandations de santé (notifications)",
}
CONSENT_STATUS_LABELS = {"accepted": "Accepté", "declined": "Refusé", "never_answered": "Sans réponse"}

# Two requests further apart than this are two visits.
VISIT_GAP_MINUTES = 30
# The sections a visit lists, most requested first.
VISIT_SECTIONS = 5

_PATIENT_DIR_RE = re.compile(r"^patient_(\w+)$")
# Doctolib's vocabulary has this shape ("done", "no_show_but_ok", "fr"):
# a replaced sentence ("Calme beau.") does not.
_WORD_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# A section of the app: lower case, as Doctolib names its routes.
_SECTION_RE = re.compile(r"^[a-z][a-z0-9_\-]*(?:\.json)?$")
_VIDEO_RE = re.compile(r"vid[ée]o|t[ée]l[ée]consultation", re.IGNORECASE)

Row = Dict[str, str]


def _get(row: Row, *names: str) -> Optional[str]:
    for name in names:
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _read_rows(path: Path) -> List[Row]:
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            return [row for row in csv.DictReader(handle) if any((v or "").strip() for v in row.values() if v)]
    except (OSError, csv.Error):
        return []


def _header(path: Path) -> List[str]:
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            return [h.strip() for h in next(csv.reader(handle), [])]
    except (OSError, csv.Error):
        return []


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError):
        return None


def _clean_fields(fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kept = {key: value for key, value in fields.items() if value not in (None, "", [])}
    return kept or None


def parse_local(value: Any) -> Optional[datetime]:
    """"2030-05-04 10:00:00 +0200" -> that moment, aware (None if it isn't a
    date). An ISO string ("2030-05-04T08:00:00.12345Z") or a plain date
    (read as UTC) too."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python before 3.11 reads at most six digits of a fraction.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    for parse in (
        lambda t: datetime.strptime(t, "%Y-%m-%d %H:%M:%S %z"),
        datetime.fromisoformat,
    ):
        try:
            parsed = parse(text)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def to_utc(moment: Optional[datetime]) -> Optional[datetime]:
    """The naive UTC datetime the app stores."""
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment else None


def parse_day(value: Any) -> Optional[str]:
    """"1990-01-15" -> "15/01/1990" (None if it isn't a date)."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip()[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return None


def person_name(*parts: Optional[str]) -> Optional[str]:
    """A practitioner's or a patient's name, written one way: "LE GRAND" and
    "Le Grand " are "Le Grand"; "Hélène Dupont" stays as it is."""
    words = []
    for part in parts:
        for word in (part or "").split():
            if word.isupper() and len(word) > 1:
                word = re.sub(r"[^\W\d_]+", lambda m: m.group().capitalize(), word.lower())
            words.append(word)
    return " ".join(words) or None


def status_label(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    key = value.strip().lower()
    if key in STATUS_LABELS:
        return STATUS_LABELS[key]
    # An unknown status of Doctolib's shape ("rescheduled") is shown as it
    # is; anything else (an anonymized copy's sentence) is not a status.
    return key.replace("_", " ").capitalize() if _WORD_RE.match(key) else None


def _minutes_text(minutes: Optional[float]) -> Optional[str]:
    return f"{minutes:.0f} min" if minutes is not None and minutes >= 0 else None


def device_label(user_agent: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(the device, the app version) a request came from:
    "react-native/android/9.1.0/16/..." -> ("Application Android", "9.1.0"),
    a browser's user agent -> ("Navigateur (Windows)", None)."""
    if not user_agent:
        return None, None
    text = user_agent.strip()
    parts = text.split("/")
    if parts[0].lower() == "react-native" and len(parts) >= 2:
        system = {"android": "Android", "ios": "iOS"}.get(parts[1].lower(), parts[1])
        return f"Application {system}", parts[2] if len(parts) > 2 and re.match(r"^\d[\d.]*$", parts[2]) else None
    lower = text.lower()
    for needle, system in (("iphone", "iPhone"), ("ipad", "iPad"), ("android", "Android"), ("windows", "Windows"),
                           ("mac os", "macOS"), ("linux", "Linux")):
        if needle in lower:
            return f"Navigateur ({system})", None
    return ("Navigateur", None) if lower.startswith("mozilla/") else ("Autre", None)


def url_section(path: Optional[str]) -> Optional[str]:
    """"/patient_appointments/v*/homepage" -> "patient_appointments": the
    app's section, nothing of the rest of the path."""
    if not path:
        return None
    first = path.strip().lstrip("/").split("/", 1)[0].split("?", 1)[0]
    return first if first and _SECTION_RE.match(first) else None


def _patient_dirs(root: Path) -> List[Path]:
    """The profiles' folders: patient_<id>/ holding at least one known file."""
    names = ("appointments.csv", "online_identity.csv", "health_reminders.json", "health_profile.json")
    found = {path.parent for name in names for path in root.rglob(name)}
    return sorted(found)


def _patient_key(folder: Path) -> str:
    match = _PATIENT_DIR_RE.match(folder.name)
    return match.group(1) if match else folder.name


@register
class DoctolibImporter(BaseImporter):
    key = "doctolib"
    label = "Doctolib"
    type_labels = {
        APPOINTMENT_TYPE: "Rendez-vous",
        PATIENT_TYPE: "Profil patient",
        REMINDER_TYPE: "Rappel de prévention",
        HEALTH_RECORD_TYPE: "Profil de santé",
        CONSENT_TYPE: "Consentement",
        VISIT_TYPE: "Visite sur Doctolib",
    }

    def detect(self, root: Path) -> bool:
        """By the files' headers, not their folders' names (an anonymized
        copy renames those): appointments with their practitioner, consents
        with their subject, or the log with its session."""
        for path in root.rglob("appointments.csv"):
            if {"hcp_last_name", "visit_motive_name", "speciality_name"} & set(_header(path)):
                return True
        for path in root.rglob("consents.csv"):
            if {"consent_name", "subject_type"} <= set(_header(path)):
                return True
        for path in root.rglob("logs.csv"):
            if {"ssid", "url.path"} <= set(_header(path)):
                return True
        return False

    def parse(self, root: Path) -> Iterator[NormalizedItem]:
        holder = self._holder(root)
        patients: Dict[str, Dict[str, Optional[str]]] = {}
        folders = _patient_dirs(root)
        for folder in folders:
            patients[_patient_key(folder)] = self._identity(folder, holder)

        readers = []
        for folder in folders:
            patient = patients[_patient_key(folder)]
            readers += [
                lambda f=folder, p=patient: self._patient(f, p),
                lambda f=folder, p=patient: self._appointments(f, p),
                lambda f=folder, p=patient: self._reminders(f, p),
                lambda f=folder, p=patient: self._health_records(f, p),
            ]
        readers += [
            lambda: self._consents(root, patients),
            lambda: self._visits(root),
        ]
        for read in readers:
            try:
                items = list(read())
            except Exception:
                continue  # a file that doesn't parse is skipped, not the export
            yield from items

    # -- account.csv: first_name, last_name, birthdate, phone_number, email,
    # country, language. Read only to tell the holder's profile from the
    # relatives'.

    @staticmethod
    def _holder(root: Path) -> Optional[Tuple[str, str]]:
        for path in root.rglob("account.csv"):
            for row in _read_rows(path):
                first, born = _get(row, "first_name"), _get(row, "birthdate")
                if first:
                    return first.casefold(), (born or "")[:10]
        return None

    # -- patient_<id>/online_identity.csv: creation_date, first_name,
    # last_name, gender, birth_name, birthdate, place_of_birth, address,
    # city, zipcode, phone_number, email.

    @staticmethod
    def _identity(folder: Path, holder: Optional[Tuple[str, str]]) -> Dict[str, Optional[str]]:
        rows = _read_rows(folder / "online_identity.csv")
        row = rows[0] if rows else {}
        first = person_name(_get(row, "first_name"))
        born = (_get(row, "birthdate") or "")[:10]
        is_holder = bool(holder and first and first.casefold() == holder[0] and (not holder[1] or holder[1] == born))
        return {
            "key": _patient_key(folder),
            "first_name": first,
            "name": person_name(_get(row, "first_name"), _get(row, "last_name")),
            "role": HOLDER_LABEL if is_holder else RELATIVE_LABEL if holder else None,
            "row": row,
        }

    def _patient(self, folder: Path, patient: Dict[str, Any]) -> Iterator[NormalizedItem]:
        row = patient["row"]
        if not row:
            return
        gender = (_get(row, "gender") or "").lower()
        fields = {
            "Profil": patient["role"],
            "Prénom": patient["first_name"],
            "Né(e) le": parse_day(_get(row, "birthdate")),
            "Sexe": {"male": "Homme", "female": "Femme"}.get(gender),
        }
        yield NormalizedItem(
            item_type=PATIENT_TYPE,
            category="Profils",
            timestamp=to_utc(parse_local(_get(row, "creation_date"))),
            title=patient["name"] or patient["first_name"] or "Profil",
            content=patient["role"],
            context=f"doctolib-patient-{patient['key']}",
            fields=_clean_fields(fields),
            raw={k: row.get(k) for k in ("creation_date", "first_name", "last_name", "gender", "birthdate")},
        )

    # -- patient_<id>/appointments.csv: start_date, end_date, hcp_first_name,
    # hcp_last_name, status, visit_motive_name, speciality_name.

    def _appointments(self, folder: Path, patient: Dict[str, Any]) -> Iterator[NormalizedItem]:
        for row in _read_rows(folder / "appointments.csv"):
            try:
                item = self._appointment(row, patient)
            except Exception:
                continue
            if item is not None:
                yield item

    def _appointment(self, row: Row, patient: Dict[str, Any]) -> Optional[NormalizedItem]:
        start, end = parse_local(_get(row, "start_date")), parse_local(_get(row, "end_date"))
        if start is None:
            return None
        practitioner = person_name(_get(row, "hcp_first_name"), _get(row, "hcp_last_name"))
        specialty = _get(row, "speciality_name")
        motive = _get(row, "visit_motive_name")
        minutes = (end - start).total_seconds() / 60 if end and end >= start else None
        fields = {
            PATIENT_FIELD: patient["first_name"],
            PRACTITIONER_FIELD: practitioner or specialty,
            SPECIALTY_FIELD: specialty,
            "Motif": motive,
            STATUS_FIELD: status_label(_get(row, "status")),
            START_FIELD: start.strftime("%d/%m/%Y %H:%M"),
            DURATION_FIELD: _minutes_text(minutes),
            "Téléconsultation": "Oui" if motive and _VIDEO_RE.search(motive) else None,
        }
        return NormalizedItem(
            item_type=APPOINTMENT_TYPE,
            category="Rendez-vous",
            timestamp=to_utc(start),
            title=motive or specialty or "Rendez-vous",
            content=specialty,
            author=practitioner or specialty,
            context=f"doctolib-appointment-{patient['key']}-{to_utc(start).isoformat()}",
            fields=_clean_fields(fields),
            raw=row,
        )

    # -- patient_<id>/health_reminders.json: {"data": [{health_reminder_id,
    # health_reminder_title, completion_reason, completed_at, deleted_at}]}.

    def _reminders(self, folder: Path, patient: Dict[str, Any]) -> Iterator[NormalizedItem]:
        data = _load_json(folder / "health_reminders.json")
        entries = data.get("data") if isinstance(data, dict) else data
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            title = entry.get("health_reminder_title")
            if not isinstance(title, str) or not title.strip():
                continue
            completed, deleted = parse_local(entry.get("completed_at")), parse_local(entry.get("deleted_at"))
            status = "Supprimé" if deleted else "Fait" if completed else "À faire"
            reason = entry.get("completion_reason")
            fields = {
                PATIENT_FIELD: patient["first_name"],
                STATUS_FIELD: status,
                "Fait parce que": reason if isinstance(reason, str) else None,
                "Fait le": completed.strftime("%d/%m/%Y") if completed else None,
                "Supprimé le": deleted.strftime("%d/%m/%Y") if deleted else None,
            }
            key = entry.get("health_reminder_id") or title
            yield NormalizedItem(
                item_type=REMINDER_TYPE,
                category="Prévention",
                # Dated by what became of it: a reminder still to do has no date.
                timestamp=to_utc(completed or deleted),
                title=title.strip(),
                # Not the status: it changes from one export to the next, and
                # content is part of what identifies an item (app/dedup.py).
                author=patient["first_name"],
                context=f"doctolib-reminder-{key}",
                fields=_clean_fields(fields),
                raw=entry,
            )

    # -- patient_<id>/health_profile.json: {id, biologicalSex, birthDate,
    # allergyIntolerances: [...], conditions: [...], medicationStatements:
    # [...], vaccinations: [...], ...}. Every list was empty in the export
    # this was written from: an entry is read by the names FHIR gives such
    # things, and by its plain values otherwise.

    def _health_records(self, folder: Path, patient: Dict[str, Any]) -> Iterator[NormalizedItem]:
        data = _load_json(folder / "health_profile.json")
        if not isinstance(data, dict):
            return
        for section, entries in data.items():
            if not isinstance(entries, list):
                continue
            label = HEALTH_SECTIONS.get(section) or re.sub(r"(?<!^)([A-Z])", r" \1", section).capitalize()
            for index, entry in enumerate(entries):
                item = self._health_record(entry, label, patient, f"{section}-{index}")
                if item is not None:
                    yield item

    @staticmethod
    def _health_record(entry: Any, section: str, patient: Dict[str, Any], key: str) -> Optional[NormalizedItem]:
        if isinstance(entry, str):
            entry = {"name": entry}
        if not isinstance(entry, dict):
            return None
        flat = _flatten(entry)
        title = next((flat[k] for k in flat if k.split(".")[-1] in ("display", "text", "name", "label", "title")
                      and isinstance(flat[k], str) and flat[k].strip()), None)
        when = next((parse_local(flat[k]) for k in flat if re.search(r"(date|datetime|_at|recorded|onset|occurrence)",
                                                                    k, re.IGNORECASE) and parse_local(flat[k])), None)
        fields = {"Rubrique": section, PATIENT_FIELD: patient["first_name"]}
        for name, value in flat.items():
            if name.split(".")[-1] in ("id", "resourceType") or value in (None, ""):
                continue
            fields[name] = value
            if len(fields) >= 20:
                break
        record_id = entry.get("id")
        return NormalizedItem(
            item_type=HEALTH_RECORD_TYPE,
            category="Profil de santé",
            timestamp=to_utc(when),
            title=(title or section).strip(),
            content=section,
            author=patient["first_name"],
            context=f"doctolib-health-{patient['key']}-{record_id or key}",
            fields=_clean_fields(fields),
            raw=entry,
        )

    # -- consents.csv: consent_name, consent_status, subject_type (account
    # or patient), subject_id, country.

    def _consents(self, root: Path, patients: Dict[str, Dict[str, Any]]) -> Iterator[NormalizedItem]:
        for path in root.rglob("consents.csv"):
            for row in _read_rows(path):
                name = _get(row, "consent_name")
                if not name:
                    continue
                subject_type, subject = (_get(row, "subject_type") or "").lower(), _get(row, "subject_id")
                if subject_type == "patient":
                    whom = (patients.get(subject or "") or {}).get("first_name") or "Un profil"
                else:
                    whom = "Le compte"
                status = _get(row, "consent_status")
                answer = CONSENT_STATUS_LABELS.get((status or "").lower()) or status_label(status)
                title = CONSENT_LABELS.get(name.lower()) or name.replace("_", " ").capitalize()
                yield NormalizedItem(
                    item_type=CONSENT_TYPE,
                    category="Consentements",
                    title=title,
                    author=whom,
                    context=f"doctolib-consent-{name}-{subject_type}-{subject or ''}",
                    fields=_clean_fields({"Réponse": answer, "Concerne": whom, "Pays": _get(row, "country")}),
                    raw=row,
                )

    # -- logs.csv: @timestamp, account_id, source.ip, ssid,
    # user_agent.original, url.path -- one line per request, newest first.

    def _visits(self, root: Path) -> Iterator[NormalizedItem]:
        requests: Dict[str, List[Tuple[datetime, Row]]] = {}
        for path in root.rglob("logs.csv"):
            for row in _read_rows(path):
                when = to_utc(parse_local(_get(row, "@timestamp")))
                if when is None:
                    continue
                device, _version = device_label(_get(row, "user_agent.original"))
                session = _get(row, "ssid") or device or ""
                requests.setdefault(session, []).append((when, row))
        for lines in requests.values():
            lines.sort(key=lambda pair: pair[0])
            for visit in _split_visits(lines):
                yield self._visit(visit)

    @staticmethod
    def _visit(lines: List[Tuple[datetime, Row]]) -> NormalizedItem:
        first, last = lines[0][0], lines[-1][0]
        agents = [_get(row, "user_agent.original") for _when, row in lines]
        device, version = device_label(next((a for a in reversed(agents) if a), None))
        addresses: List[str] = []
        sections: Dict[str, int] = {}
        for _when, row in lines:
            address = _get(row, "source.ip")
            if address and address not in addresses:
                addresses.append(address)
            section = url_section(_get(row, "url.path"))
            if section:
                sections[section] = sections.get(section, 0) + 1
        top = sorted(sections, key=lambda s: (-sections[s], s))[:VISIT_SECTIONS]
        minutes = (last - first).total_seconds() / 60
        fields = {
            "Appareil": device,
            "Version de l'application": version,
            "Adresse IP": ", ".join(addresses),
            "Requêtes": len(lines),
            DURATION_FIELD: _minutes_text(minutes) if len(lines) > 1 else None,
            "Rubriques": ", ".join(top),
        }
        return NormalizedItem(
            item_type=VISIT_TYPE,
            category="Connexions",
            timestamp=first,
            title=device or "Visite",
            author=device,
            context=f"doctolib-visit-{first.isoformat()}",
            fields=_clean_fields(fields),
            raw={"first": first.isoformat(), "last": last.isoformat(), "requests": len(lines),
                 "addresses": addresses, "sections": sections},
        )


def _split_visits(lines: List[Tuple[datetime, Row]]) -> Iterable[List[Tuple[datetime, Row]]]:
    visit: List[Tuple[datetime, Row]] = []
    for when, row in lines:
        if visit and when - visit[-1][0] > timedelta(minutes=VISIT_GAP_MINUTES):
            yield visit
            visit = []
        visit.append((when, row))
    if visit:
        yield visit


def _flatten(value: Any, prefix: str = "") -> Dict[str, Any]:
    """{"code": {"text": "x"}, "dose": 2} -> {"code.text": "x", "dose": 2};
    a list of plain values is joined, a list of objects numbered."""
    flat: Dict[str, Any] = {}
    if isinstance(value, dict):
        for key, sub in value.items():
            flat.update(_flatten(sub, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        if all(not isinstance(v, (dict, list)) for v in value):
            if value:
                flat[prefix] = ", ".join(str(v) for v in value)
        else:
            for index, sub in enumerate(value):
                flat.update(_flatten(sub, f"{prefix}[{index}]"))
    elif value is not None:
        flat[prefix] = value
    return flat


# ────────────────────────────────────────────────
# Anonymization (app/anonymize.py)
# ────────────────────────────────────────────────

_ENUM_COLUMNS = {"status", "speciality_name", "gender", "consent_name", "consent_status", "subject_type", "country",
                 "language"}
_FIRST_NAME_COLUMNS = {"first_name", "hcp_first_name"}
_LAST_NAME_COLUMNS = {"last_name", "hcp_last_name", "birth_name"}


def anonymization_kind(column: str) -> Optional[str]:
    """How app/anonymize.py treats one Doctolib CSV column, beyond its generic
    CSV rule (dates shifted, numbers randomized, the rest replaced):

    - "enum": Doctolib's vocabulary (a status, a specialty, a consent and its
      answer, a country), kept when it has the shape of one;
    - "first_name" / "last_name": a person, replaced the same way throughout,
      so a practitioner stays one practitioner;
    - "label": a visit motive or a place, replaced the same way throughout;
    - "id": an account's or a profile's id, replaced like the folder named
      after it;
    - "email", "phone", "ip": a contact detail or an address;
    - "session": a device session, replaced the same way throughout;
    - "user_agent", "url": kept in their shape, without what identifies;
    - None: the generic rule."""
    name = column.strip().lower()
    if name in _ENUM_COLUMNS:
        return "enum"
    if name in _FIRST_NAME_COLUMNS:
        return "first_name"
    if name in _LAST_NAME_COLUMNS:
        return "last_name"
    if name in ("visit_motive_name", "place_of_birth", "address", "city"):
        return "label"
    if name in ("subject_id", "account_id"):
        return "id"
    if name == "email":
        return "email"
    if name == "phone_number":
        return "phone"
    if name == "source.ip":
        return "ip"
    if name == "ssid":
        return "session"
    if name == "user_agent.original":
        return "user_agent"
    if name == "url.path":
        return "url"
    return None


def keeps_enum_value(value: str) -> bool:
    """Whether a value has the shape of Doctolib's own words ("done",
    "no_show_but_ok", "FR") or of a specialty ("Médecin généraliste",
    "Dermatologue et vénérologue"), rather than of something a person
    wrote: a specialty is a few words, with no digit."""
    text = value.strip()
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z_]*", text)
                or re.fullmatch(r"[^\W\d_][^\W\d_'’\-]*(?:[ '’\-][^\W\d_]+){0,5}", text))


def anonymize_user_agent(value: str) -> str:
    """The app's user agent keeps its system and version, not the phone's
    model: "react-native/android/9.1.0/16/<codename>/<model>/ota/0" ->
    "react-native/android/9.1.0". A browser's is generic enough to keep."""
    parts = value.strip().split("/")
    if parts and parts[0].lower() == "react-native":
        return "/".join(parts[:3])
    return value if value.strip().lower().startswith("mozilla/") else "Autre"


def anonymize_url(value: str) -> str:
    """A request's path keeps its first section and the route-shaped parts
    after it ("v*", "consents_settings", "homepage.json"); any other part --
    a token, a town searched for, an id -- becomes "x"."""
    parts = value.strip().split("/")
    kept = []
    for index, part in enumerate(parts):
        if index <= 1 and (not part or _SECTION_RE.match(part)):
            kept.append(part)
        elif part in ("", "*", "v*", "api") or (_SECTION_RE.match(part) and ("_" in part or part.endswith(".json"))):
            kept.append(part)
        else:
            kept.append("x")
    return "/".join(kept)


# A folder of the export named after an id: private_data_export_<id>,
# patient_<id>. app/anonymize.py replaces the id, the same way as in the
# files that name it.
DIR_ID_RE = re.compile(r"^(private_data_export_|patient_)(\d+)$")

# The keys of the JSON files whose value is a date.
_JSON_DATE_KEY_RE = re.compile(r"(_at|date|Date)$")


def json_anonymization_kind(key: str) -> Optional[str]:
    """How app/anonymize.py treats one value of Doctolib's JSON files: a date
    ("completed_at", "birthDate") is shifted, the biological sex kept, a
    reminder's title and why it was done replaced the same way throughout;
    None leaves it to the generic rule (ids replaced, any other text too)."""
    if _JSON_DATE_KEY_RE.search(key):
        return "date"
    if key == "biologicalSex":
        return "enum"
    if key in ("health_reminder_title", "completion_reason"):
        return "label"
    return None
