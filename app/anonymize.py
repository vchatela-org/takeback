"""Clones an extracted export into a same-format archive with identifying
content replaced by generated fake data, so it can be handed to a third
party (a developer, support, an AI assistant) without exposing real data.

Runs on the raw extracted export (the exact files an importer's parse()
would read), not on the normalized DB rows, so folder layout, JSON schema
quirks and encoding bugs are preserved for realistic parser development.

Safety model for JSON CONTENT is default-deny: every string value is treated
as sensitive and replaced UNLESS its key is explicitly recognized as purely
technical (a timestamp, or the "uri" media-path field, rewritten rather than
dropped so the archive stays internally consistent).

Safety model for FILE/DIRECTORY NAMES is the opposite: Meta/Google's export
category names (there are dozens across Facebook/Instagram/Google Takeout,
an exhaustive allow-list is unmaintainable and guessing wrong there only
destroys useful, non-personal structure) are kept as-is by default. Only the
few directory patterns known to embed a real identity are pseudonymized: a
per-conversation folder under inbox/message_requests/archived_threads, or a
per-album folder under "Google Photos". Filenames are never renamed.
"""
import base64
import csv
import io
import json
import logging
import random
import re
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import lxml.html
from faker import Faker
from lxml import etree

from app.database import anonymized_artifact, anonymized_dir
from app.importers import airbnb, aliexpress, booking, discord, doctolib, linkedin, netflix, uber, vinted, xlsx, zalando

logger = logging.getLogger(__name__)

# Field names (lowercased) whose string value is a person's name-like identity.
NAME_KEYS = {
    "name", "sender_name", "actor", "author", "first_name", "last_name",
    "given_name", "family_name", "display_name", "nickname",
}
# Field names whose string value is a direct contact detail.
CONTACT_KEYS = {"email", "email_address", "phone_number", "phone", "address", "ip_address"}
# Substring hints on the key name for values that represent a point in time.
TIMESTAMP_HINTS = ("timestamp", "time")
# Exact GPS coordinate fields (e.g. story/photo EXIF data) -> never passed
# through: a real lat/lon pinpoints a home, workplace or trip precisely.
GPS_KEYS = {"latitude", "longitude", "lat", "lng", "lon"}
# EXIF stores dates as "YYYY:MM:DD HH:MM:SS", not ISO -- unlike every other
# timestamp shape in these exports, digits and colons make it look numeric
# enough to slip past naive parsing, so it gets its own explicit format.
EXIF_DATETIME_FORMAT = "%Y:%m:%d %H:%M:%S"
# Plain-text date shapes of LinkedIn's CSVs (each file has its own): shifted
# and written back in the same shape, so the anonymized copy still parses.
TEXT_DATE_FORMATS = (
    "%d %b %Y", "%b %Y", "%m/%d/%y, %I:%M %p", "%Y/%m/%d %H:%M:%S UTC", "%Y-%m-%d %H:%M UTC",
    "%Y-%m-%d %H:%M:%S UTC", "%a %b %d %H:%M:%S UTC %Y", "%b %d, %Y %I:%M %p", "%m/%d/%Y",
)
# A French long date ("11 octobre 2026", Zalando's shape) cannot go in the list
# above: strptime's %B is C-locale, i.e. English month names. It gets its own
# parser instead, and is written back in the same shape so the anonymized copy
# still reads as French. app/importers/zalando.py holds the same twelve months
# as a lookup table; this one is deliberately its own, because it needs the
# names in calendar order to write a shifted date back and, as
# amazon._parse_epoch_any_unit does for the same reason, a few lines duplicated
# beat a dependency on a platform module for a calendar.
_FR_MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
              "septembre", "octobre", "novembre", "décembre")
_FR_LONG_DATE_RE = re.compile(r"^(\d{1,2}) ([a-zà-ÿ]+) (\d{4})$", re.IGNORECASE)
# A compact date ("20241101", Netflix's plan changes), within a plausible range.
_YYYYMMDD_RE = re.compile(r"^(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$")
# A duration written as a clock ("0:42:13", "00:42:13").
_CLOCK_RE = re.compile(r"^(\d{1,3}):([0-5]\d):([0-5]\d)$")
# Generous upper bound (year ~2255) used only to detect the UNIT of a numeric
# timestamp: a real epoch value in seconds never exceeds this, so anything
# bigger is milliseconds/microseconds/nanoseconds and gets scaled down.
_MAX_REASONABLE_EPOCH_SECONDS = 9_000_000_000
# Meta's generic export wrapper represents "field name" two ways: as a real
# JSON key (string_map_data: {"Comment": {...}}, already safe since object
# keys are never rewritten) or as the VALUE of a "label" field
# (label_values: [{"label": "Comment", "value": ...}]). The label itself is
# drawn from Meta's fixed internal vocabulary, not user content, so unlike
# "value"/"href" it must be preserved for the data to stay legible.
PRESERVE_VALUE_KEYS = {"label"}
# An object key that is an e-mail address (Booking's marketing data is keyed by
# the account's address): object keys are otherwise never rewritten, so this
# one would leave the address in the anonymized copy.
_EMAIL_KEY_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

# 1x1 transparent PNG used as a stand-in for every media file, so the archive
# keeps its exact file layout without carrying any real photo/video/audio.
PLACEHOLDER_MEDIA_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

# Above this size a .json or .csv file is not read whole: the text, its parsed
# objects and their rewritten copy would all sit in memory at once, several
# times the file's size. Discord's analytics files run to gigabytes; read whole,
# a single one drove the app past 9 GB and took its host down with it.
MAX_IN_MEMORY_FILE_BYTES = 128 * 1024 * 1024
# A JSON Lines file (one JSON object per line, under a .json name: Discord's
# Activity/Activité events) is rewritten one line at a time, and only its
# first lines are kept: a sample is what an anonymized copy is for, and the
# rest would only make the archive huge.
MAX_JSON_LINES = 5000
# ...plus, for event logs, the first lines of every event type beyond that,
# so a rare event (one per month in a million lines) is still in the sample.
MAX_JSON_LINES_PER_EVENT_TYPE = 10
_EVENT_TYPE_RE = re.compile(r'"event_type"\s*:\s*"([^"]*)"')
# The longest first line read to tell JSON Lines from a regular JSON document:
# a minified document is one huge line, and must not be read whole to find out.
_MAX_JSON_LINE_BYTES = 1024 * 1024

MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic",
    ".mp4", ".mov", ".avi", ".webm", ".mp3", ".m4a", ".wav", ".ogg",
}

# A directory whose PARENT (by exact name, case-insensitive) is one of these
# is a real identity, not a product category: a Facebook/Instagram message
# thread is named after its participant(s), a Google Photos album folder is
# named after the (often personal) album title the user gave it.
PERSONAL_DIR_PARENTS = {"inbox", "message_requests", "archived_threads", "filtered_threads", "google photos"}


def _corrupt_like_meta(text: str) -> str:
    """Reproduce the Facebook/Instagram export mojibake bug (UTF-8 bytes
    decoded as Latin-1) so anonymized fixtures still exercise fix_mojibake()."""
    try:
        return text.encode("utf-8").decode("latin1")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return text


def _is_id_key(key_lower: str) -> bool:
    """Arbitrary platform identifiers (a numeric Facebook id, a uid) are
    pseudonymized with a consistent mapping rather than left as a real,
    potentially-reversible identifier -- but never faked as free text."""
    return key_lower in ("id", "fbid") or key_lower.endswith(("_id", "_uid"))


class PathAnonymizer:
    """Pseudonymizes ONLY directory names matching a known-personal pattern,
    memoized so the same real name maps to the same fake name everywhere
    (the folder entry itself AND any "uri" field elsewhere in the JSON that
    references that same path). Filenames are always left untouched."""

    def __init__(self, faker: Faker):
        self._faker = faker
        self._map: dict[str, str] = {}

    def _fake_dir_name(self, name: str) -> str:
        if name not in self._map:
            self._map[name] = self._faker.slug()
        return self._map[name]

    def rename_relpath(self, rel_posix: str) -> str:
        parts = [p for p in rel_posix.replace("\\", "/").split("/") if p]
        if not parts:
            return rel_posix
        new_parts = list(parts)
        for i in range(len(parts) - 1):  # never touch the last segment (the filename)
            parent = parts[i - 1].lower() if i > 0 else ""
            if parent in PERSONAL_DIR_PARENTS:
                new_parts[i] = self._fake_dir_name(parts[i])
        return "/".join(new_parts)


class Anonymizer:
    def __init__(self, paths: PathAnonymizer, corrupt_encoding: bool = False, json_rule=None, key_rule=None):
        self._faker = Faker("fr_FR")
        self._paths = paths
        self._map: dict[str, str] = {}
        self._corrupt_encoding = corrupt_encoding
        # A platform's own rule for a JSON value, by its key (see
        # _JSON_VALUE_RULES): (key, value) -> the value to write, or
        # _GENERIC to leave it to walk()'s generic rules.
        self._json_rule = json_rule
        # A source's own rule for object keys (_JSON_KEY_RULES): key -> the
        # key to write. Discord keys its index files by channel/server id.
        self._key_rule = key_rule
        # One offset for the whole export: real dates are shifted, not
        # scrambled, so relative ordering/duration between events survives.
        self._day_offset = timedelta(days=random.randint(30, 900) * random.choice([-1, 1]))

    def _maybe_corrupt(self, text: str) -> str:
        return _corrupt_like_meta(text) if self._corrupt_encoding else text

    def _remember(self, original: str, generate) -> str:
        original = str(original)
        if original not in self._map:
            self._map[original] = generate()
        return self._map[original]

    def _pseudo_name(self, value: str) -> str:
        return self._maybe_corrupt(self._remember(value, self._faker.name))

    def _pseudo_contact(self, key: str, value: str) -> str:
        if "email" in key:
            return self._remember(value, self._faker.email)
        if "phone" in key:
            return self._remember(value, self._faker.phone_number)
        if "address" in key:
            return self._maybe_corrupt(self._remember(value, self._faker.address))
        if "ip" in key:
            return self._remember(value, self._faker.ipv4)
        return self._remember(value, self._faker.word)

    def _pseudo_text(self, value: str) -> str:
        word_count = max(1, min(len(value.split()), 40))
        return self._maybe_corrupt(self._faker.sentence(nb_words=word_count))

    def _pseudo_id(self, value: Any) -> Any:
        replacement = self._remember(value, lambda: str(random.randint(10**10, 10**18)))
        return int(replacement) if isinstance(value, int) else replacement

    def _pseudo_amount(self, value: str) -> str:
        """A numeric-looking CSV cell (price, tax, quantity...) is replaced
        with a random plausible number of similar shape (decimal vs. whole)
        rather than free text -- otherwise a column like Amazon's "Total
        Owed" would turn into a nonsense sentence, making the anonymized
        copy useless for verifying amount-parsing logic against. A
        non-numeric placeholder (Amazon uses the literal string
        "Not Available" in several numeric columns) isn't actually a
        number, so it falls back to the normal text treatment."""
        stripped = value.strip()
        try:
            num = float(stripped.replace(",", ""))
        except ValueError:
            return self._pseudo_text(value)
        is_int = "." not in stripped and "," not in stripped
        # A whole-number column here is virtually always a quantity, which
        # is never 0 on a real order line -- floor the fake value at 1 so
        # it doesn't produce an unrealistic edge case the real data never
        # had (a decimal amount can still land near 0, e.g. a small tax).
        floor = 1 if is_int else 0
        fake = random.uniform(floor, max(abs(num) * 2, floor + 1))
        if is_int:
            return str(max(int(fake), floor))
        text = f"{fake:.2f}"
        # A nonzero amount must stay nonzero: a small draw used to print as
        # "0.00", which reads as "nothing charged" to an importer that skips
        # zero amounts -- Netflix's billing groups a charge by its gross
        # amount, so its anonymized rows were classified differently at
        # random. Keep the shape the real value had.
        if num and text == "0.00":
            text = "0.01"
        return text

    def _pseudo_clock(self, value: str) -> str:
        """A duration written as a clock ("0:42:13", Netflix's time watched
        and bookmarks) gets a random one of the same order of magnitude, like
        any other number -- as text it would turn into a sentence, and the
        anonymized copy would lose every watch time."""
        match = _CLOCK_RE.match(value.strip())
        if not match:
            return self._pseudo_text(value)
        hours, minutes, seconds = (int(part) for part in match.groups())
        total = hours * 3600 + minutes * 60 + seconds
        fake = random.randint(0, max(total * 2, 60))
        return f"{fake // 3600:02d}:{fake % 3600 // 60:02d}:{fake % 60:02d}"

    def _pseudo_gps(self, value: Any) -> Any:
        if not isinstance(value, (int, float)):
            return value
        fake = random.uniform(-90, 90) if abs(value) <= 90 else random.uniform(-180, 180)
        return round(fake, 6)

    def _jitter_timestamp(self, value: Any) -> Any:
        # Safety net first: whatever shape this turns out to be, a
        # timestamp-hinted key must never leave this function holding its
        # original real value -- every return path below is either a
        # shifted date or an explicit fallback, never a bare `return value`.
        try:
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and len(value) == 4 and value.isdigit() and 1900 <= int(value) <= 2100:
                # A bare year (LinkedIn's studies), not an epoch value.
                return str(int(value) + round(self._day_offset.days / 365))
            if isinstance(value, str) and _YYYYMMDD_RE.match(value):
                # A compact date (Netflix's plan changes: "20241101"), not an
                # epoch value: read as one, it would be a day of 1970 and come
                # out as a negative number. A real epoch in seconds has ten
                # digits, never eight.
                try:
                    return (datetime.strptime(value, "%Y%m%d") + self._day_offset).strftime("%Y%m%d")
                except ValueError:
                    pass
            if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
                num = float(value)
                # Google in particular mixes epoch seconds, milliseconds,
                # microseconds (Keep's createdTimestampUsec) AND nanoseconds
                # (Google Fit/Pixel diagnostics) depending on the field --
                # a single "is it bigger than 1e12 -> must be milliseconds"
                # guess mistook micro/nanosecond values for milliseconds and
                # produced a shifted date with a 5-to-6-digit year (datetime
                # then raises "year N is out of range"). Repeatedly scale
                # down by 1000 until the magnitude looks like real epoch
                # seconds instead of assuming a single fixed unit.
                divisor = 1
                scaled = num
                while abs(scaled) > _MAX_REASONABLE_EPOCH_SECONDS and divisor < 10**9:
                    scaled /= 1000
                    divisor *= 1000
                dt = datetime.fromtimestamp(scaled)
                shifted_num = (dt + self._day_offset).timestamp() * divisor
                return str(int(shifted_num)) if isinstance(value, str) else type(value)(shifted_num)
            if isinstance(value, str):
                try:
                    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    shifted = dt + self._day_offset
                    return shifted.isoformat().replace("+00:00", "Z")
                except ValueError:
                    pass
                try:
                    dt = datetime.strptime(value, EXIF_DATETIME_FORMAT)
                    shifted = dt + self._day_offset
                    return shifted.strftime(EXIF_DATETIME_FORMAT)
                except ValueError:
                    pass
                # A range ("Oct 8, 2026 10:00 AM - Oct 8, 2026 11:00 AM"):
                # both ends shifted.
                parts = [self._shift_text_date(part) for part in value.split(" - ")]
                if all(parts):
                    return " - ".join(parts)
        except (OverflowError, OSError, ValueError):
            # ValueError included because datetime raises it (not
            # OverflowError) for a shifted result outside year 1-9999 --
            # exactly the "year N is out of range" crash this whole rewrite
            # is fixing. The magnitude scaling above should already keep
            # real data in range; this stays as the last-resort net for
            # whatever it doesn't anticipate.
            pass
        # Unrecognized date format under a timestamp-hinted key: don't risk
        # leaking the real value verbatim, replace it with faked text instead.
        return self._pseudo_text(value) if isinstance(value, str) else value

    def _shift_text_date(self, value: str) -> Optional[str]:
        text = value.strip()
        # The English formats go FIRST: "12 Mar 2024" has the very same shape as
        # "12 mars 2024" ("%d %b %Y" is a C-locale abbreviation, French month
        # names are not), so a French parser claiming it blindly would turn a
        # valid LinkedIn date into a sentence.
        for fmt in TEXT_DATE_FORMATS:
            try:
                return (datetime.strptime(text, fmt) + self._day_offset).strftime(fmt)
            except ValueError:
                continue
        match = _FR_LONG_DATE_RE.match(text)
        if match and match.group(2).lower() in _FR_MONTHS:
            try:
                month = _FR_MONTHS.index(match.group(2).lower()) + 1
                shifted = datetime(int(match.group(3)), month, int(match.group(1))) + self._day_offset
            except ValueError:
                return None
            return f"{shifted.day} {_FR_MONTHS[shifted.month - 1]} {shifted.year}"
        return None

    def _key(self, key: str) -> str:
        """An object key, kept -- unless it is an e-mail address."""
        if isinstance(key, str) and _EMAIL_KEY_RE.match(key):
            return self._pseudo_contact("email", key)
        if self._key_rule is not None:
            return self._key_rule(self, key)
        return key

    def walk(self, key: str, value: Any) -> Any:
        if isinstance(value, dict):
            # Meta's generic nested-group wrapper pairs a "dict" (child
            # entries) with a "title" that is the group's section header,
            # not user content -- e.g. {"dict": [...], "title": "Ad topics"}.
            # Only in that specific pairing is "title" structural; on its
            # own (a post/thread title) it stays subject to the normal rule.
            is_label_group = "dict" in value
            return {
                self._key(k): (v if (k == "title" and is_label_group) else self.walk(k, v))
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self.walk(key, v) for v in value]

        if self._json_rule is not None:
            replaced = self._json_rule(self, key, value)
            if replaced is not _GENERIC:
                return replaced

        key_lower = key.lower()

        if key_lower in PRESERVE_VALUE_KEYS:
            return value

        if key_lower in GPS_KEYS:
            return self._pseudo_gps(value)

        if any(hint in key_lower for hint in TIMESTAMP_HINTS):
            return self._jitter_timestamp(value)

        if key_lower == "uri" and isinstance(value, str):
            return self._paths.rename_relpath(value)

        if _is_id_key(key_lower) and isinstance(value, (int, str)):
            return self._pseudo_id(value)

        if isinstance(value, str):
            if key_lower in NAME_KEYS:
                return self._pseudo_name(value)
            if key_lower in CONTACT_KEYS:
                return self._pseudo_contact(key_lower, value)
            # Default-deny: any other text field is treated as free-form
            # content and fully replaced. We never try to guess which
            # unrecognized fields are "safe" to keep verbatim.
            return self._pseudo_text(value)

        return value  # numbers/bools/null: structural (counts, flags, schema-level values)


def _anonymize_csv_row(anonymizer: Anonymizer, row: list, columns: list, cell_rule=None) -> list:
    """One CSV row, cell by cell: a date/time-like column (by name) is jittered
    the same way JSON timestamps are (real per-row dates, chronological order
    preserved), and any other cell that is a bare number gets a random
    plausible number of similar shape via _pseudo_amount() (which itself falls
    back to full text replacement for anything that doesn't actually parse as
    one). Detecting numeric CELLS rather than matching amount/quantity/
    duration-ish column NAMES against a keyword list kept needing a new keyword
    every time another real export turned up one more numeric column it didn't
    cover (Amazon alone: Total Owed, Quantity, Duration Ms, Book Length
    Milliseconds, total_reading_millis...).
    `cell_rule(column, value)`: a platform's own treatment of some of its
    columns (Netflix's, _netflix_cell), consulted first; None falls back to the
    rule above."""
    new_row = []
    for i, cell in enumerate(row):
        if not cell:
            new_row.append(cell)
            continue
        col = columns[i] if i < len(columns) else ""
        if cell_rule is not None:
            ruled = cell_rule(col, cell)
            if ruled is not None:
                new_row.append(ruled)
                continue
        # "time" alone also catches "timestamp" (Kindle's
        # start_timestamp/end_timestamp, missing a "date" substring) and
        # "Start Time"/"Device Record Time"-style columns seen across several
        # real Amazon files. LinkedIn names its date columns "Connected On",
        # "Sent At"... Zalando's are French ("Compte créé le"), and Reddit's
        # snake_case ("sent_at", "read_at"), Netflix's end in "Ts" ("Event Utc
        # Ts", "Subscription Opened Ts").
        if "date" in col or "time" in col or col.endswith((" on", " at", "_at", " le", " ts")):
            new_row.append(str(anonymizer._jitter_timestamp(cell)))
        elif _CLOCK_RE.match(cell.strip()):
            new_row.append(anonymizer._pseudo_clock(cell))
        else:
            new_row.append(anonymizer._pseudo_amount(cell))
    return new_row


def _anonymize_csv(anonymizer: Anonymizer, text: str, escapechar: Optional[str] = None,
                   header: Optional[tuple] = None, cell_rule=None) -> str:
    """Keeps the header row (column names are structural) verbatim, then
    anonymizes each data cell (see _anonymize_csv_row). Without that dispatch a
    CSV export would have its Order Date and Total Owed columns turned into
    nonsense sentences right alongside the genuinely sensitive Product Name
    column, leaving nothing usable to verify date/amount parsing logic against.
    (A cell written with its currency inside it -- Zalando's "35,00 €" -- still
    reaches _pseudo_amount as something it cannot parse as a number, and comes
    out as a sentence; the date columns and every bare number are the ones this
    keeps readable.)
    `escapechar`: how the platform's importer reads this file (LinkedIn's
    Comments.csv, linkedin.csv_escapechar); written back standard.
    `header`: the column names to use for a file that ships WITHOUT a header row
    (Zalando's orders-products.csv, zalando.csv_header_for). Such a file has no
    header to keep, and its FIRST line is real data -- reading it as one would
    write a real order id, article number and product name out verbatim."""
    reader = csv.reader(io.StringIO(text), escapechar=escapechar)
    rows = list(reader)
    if not rows:
        return text
    out = io.StringIO()
    writer = csv.writer(out)

    if header is not None:
        columns = [str(name).strip().lower() for name in header]
        for row in rows:
            if not any(cell.strip() for cell in row):
                writer.writerow(row)
                continue
            writer.writerow(_anonymize_csv_row(anonymizer, row, columns, cell_rule))
        return out.getvalue()

    # LinkedIn's Connections.csv opens with "Notes:", a note and a blank
    # line before its header row: kept in that shape (the note itself
    # replaced, like any text), so the header stays a header.
    start = 0
    if len(rows[0]) == 1 and rows[0][0].strip().endswith(":"):
        blank = next((i for i, r in enumerate(rows) if i and not any(c.strip() for c in r)), None)
        if blank is not None:
            writer.writerow(rows[0])
            for row in rows[1:blank]:
                writer.writerow([anonymizer._pseudo_text(c) if c.strip() else c for c in row])
            writer.writerow([])
            start = blank + 1
    if start >= len(rows):
        return out.getvalue()
    file_header = rows[start]
    columns = [h.strip().lower() for h in file_header]
    writer.writerow(file_header)
    for row in rows[start + 1:]:
        writer.writerow(_anonymize_csv_row(anonymizer, row, columns, cell_rule))
    return out.getvalue()


def _netflix_cell(anonymizer: Anonymizer, column: str, value: str) -> Optional[str]:
    """One cell of a Netflix CSV, by what its column is
    (netflix.anonymization_kind); None leaves it to the generic CSV rule. The
    replacements are consistent (the same profile, show or device gets the
    same fake value throughout the archive), so the anonymized copy still
    ranks watch time per profile, per show and per device."""
    kind = netflix.anonymization_kind(column)
    if kind == "profile":
        return anonymizer._remember("profile:" + value, anonymizer._faker.first_name)
    if kind == "title":
        parts = []
        for part in value.split(": "):
            if netflix.SEASON_RE.match(part.strip()):
                # "Saison 2", "Partie 1": structure, no one's data -- but only
                # the keyword and its number are kept, never what follows.
                match = re.match(r"^\S+(?:\s+\d+)?", part.strip())
                parts.append(match.group(0) if match else part)
            else:
                parts.append(anonymizer._remember("title:" + part, lambda: anonymizer._faker.sentence(nb_words=3).rstrip(".")))
        return ": ".join(parts)
    if kind == "label":
        return anonymizer._remember("label:" + value, lambda: anonymizer._faker.word().capitalize())
    if kind == "enum":
        return value if netflix.keeps_enum_value(column, value) else anonymizer._pseudo_text(value)
    if kind == "amount":
        return anonymizer._remember("amount:" + value, lambda: anonymizer._pseudo_amount(value))
    return None


def _uber_cell(anonymizer: Anonymizer, column: str, value: str) -> Optional[str]:
    """One cell of an Uber CSV, by what its column is
    (uber.anonymization_kind); None leaves it to the generic CSV rule. A city,
    a restaurant, an address or an order id gets the same fake value
    throughout the archive, so the anonymized copy still groups an order's
    rows and ranks rides per city."""
    kind = uber.anonymization_kind(column)
    if kind == "enum":
        return value if uber.keeps_enum_value(value) else anonymizer._pseudo_text(value)
    if kind == "label":
        return anonymizer._remember("label:" + value, lambda: anonymizer._faker.sentence(nb_words=3).rstrip("."))
    if kind == "id":
        return anonymizer._remember("id:" + value, lambda: anonymizer._faker.uuid4())
    return None


def _doctolib_cell(anonymizer: Anonymizer, column: str, value: str) -> Optional[str]:
    """One cell of a Doctolib CSV, by what its column is
    (doctolib.anonymization_kind); None leaves it to the generic CSV rule. A
    practitioner, a motive or a session gets the same fake value throughout
    the archive, so the anonymized copy still ranks appointments per
    practitioner and cuts the log into the same visits; an account's or a
    profile's id gets the fake id its folder gets."""
    kind = doctolib.anonymization_kind(column)
    if kind == "enum":
        return value if doctolib.keeps_enum_value(value) else anonymizer._pseudo_text(value)
    if kind == "first_name":
        return anonymizer._remember("first_name:" + value.strip().casefold(), anonymizer._faker.first_name)
    if kind == "last_name":
        return anonymizer._remember("last_name:" + value.strip().casefold(), anonymizer._faker.last_name)
    if kind == "label":
        return anonymizer._remember("label:" + value.strip().casefold(),
                                    lambda: anonymizer._faker.sentence(nb_words=3).rstrip("."))
    if kind == "id":
        return anonymizer._pseudo_id(value.strip())
    if kind == "email":
        return anonymizer._pseudo_contact("email", value)
    if kind == "phone":
        return anonymizer._pseudo_contact("phone", value)
    if kind == "ip":
        return anonymizer._pseudo_contact("ip_address", value)
    if kind == "session":
        return anonymizer._remember("session:" + value, lambda: anonymizer._faker.uuid4())
    if kind == "user_agent":
        return doctolib.anonymize_user_agent(value)
    if kind == "url":
        return doctolib.anonymize_url(value)
    return None


_CSV_CELL_RULES = {"netflix": _netflix_cell, "uber": _uber_cell, "doctolib": _doctolib_cell}

# Returned by a JSON value rule for a value it leaves to the generic rules.
_GENERIC = object()


def _booking_value(anonymizer: "Anonymizer", key: str, value: Any) -> Any:
    """One value of Booking's report.json, by its key
    (booking.anonymization_kind). A date is shifted like any timestamp,
    Booking's vocabulary kept, a property, a city or an address replaced the
    same way throughout -- so the anonymized copy still matches a
    reservation to its trip and a review to its stay."""
    kind = booking.anonymization_kind(key) if isinstance(key, str) else None
    if kind is None or isinstance(value, (dict, list)):
        return _GENERIC
    if kind == "keep" or value is None or value == "" or isinstance(value, bool):
        return value
    if kind == "date":
        return anonymizer._jitter_timestamp(value)
    if kind == "enum":
        if isinstance(value, str):
            return value if booking.keeps_enum_value(value) else anonymizer._pseudo_text(value)
        return value
    if kind == "label" and isinstance(value, str):
        return anonymizer._remember(
            "label:" + value.strip().casefold(), lambda: anonymizer._faker.sentence(nb_words=3).rstrip("."))
    return _GENERIC


def _airbnb_value(anonymizer: "Anonymizer", key: str, value: Any) -> Any:
    """One value of Airbnb's JSON files, by its key
    (airbnb.anonymization_kind). Dates shifted, Airbnb's vocabulary and
    country names kept, cities, ids, amounts and the ids inside listing and
    profile URLs replaced the same way throughout -- so the anonymized copy
    still places a stay by its searches, ties a payment to its reservation
    and a thread to its host."""
    kind = airbnb.anonymization_kind(key) if isinstance(key, str) else None
    if kind is None or isinstance(value, (dict, list)):
        return _GENERIC
    if value is None or value == "" or isinstance(value, bool):
        return value
    if kind == "date":
        return anonymizer._jitter_timestamp(value)
    if kind == "gps":
        return anonymizer._pseudo_gps(value)
    if kind == "id":
        return anonymizer._pseudo_id(value)
    if kind == "amount":
        return anonymizer._remember("amount:" + str(value), lambda: anonymizer._pseudo_amount(str(value)))
    if not isinstance(value, str):
        return value
    if kind == "enum":
        return value if airbnb.keeps_enum_value(value) else anonymizer._pseudo_text(value)
    if kind == "country":
        return value if airbnb.country_code(value) else anonymizer._remember(
            "label:" + value.strip().casefold(), lambda: anonymizer._faker.country())
    if kind == "url":
        return airbnb.replace_url_ids(value, anonymizer._pseudo_id)
    if kind == "label":
        return anonymizer._remember(
            "label:" + value.strip().casefold(), lambda: anonymizer._faker.sentence(nb_words=3).rstrip("."))
    return _GENERIC


_DISCORD_ATTACHMENT_RE = re.compile(r"^https?://[^/]+/attachments/(\d+)/(\d+)/([^?\s]*)")


def _discord_snowflake(anonymizer: "Anonymizer", value: Any) -> Any:
    """A Discord id, replaced by another of the same shape, the same one
    wherever it appears: a value, an index key, a folder name."""
    replacement = anonymizer._remember(str(value), lambda: str(random.randint(10**17, 10**19 - 1)))
    return int(replacement) if isinstance(value, int) else replacement


def _discord_label(anonymizer: "Anonymizer", value: str) -> str:
    """A channel, server or application name, replaced the same way
    throughout -- by its exact spelling: "General" and "general" are two
    channels. A channel name in Discord's slug shape stays one."""
    def generate() -> str:
        if value == value.lower() and " " not in value.strip():
            return "-".join(anonymizer._faker.words(2))
        return anonymizer._faker.sentence(nb_words=3).rstrip(".")
    return anonymizer._remember("label:" + value.strip(), generate)


def _discord_date(anonymizer: "Anonymizer", value: Any) -> Any:
    """A date shifted like any timestamp, written back in its own shape:
    "2024-02-10 14:27:24" (messages), '"2026-02-06T07:45:58Z"' (telemetry,
    quoted inside the string), epoch milliseconds."""
    if isinstance(value, str) and not value.strip('"').isdigit():
        quoted = value.startswith('"') and value.endswith('"') and len(value) > 1
        inner = value[1:-1] if quoted else value
        try:
            parsed = datetime.fromisoformat(inner.replace("Z", "+00:00"))
        except ValueError:
            return anonymizer._jitter_timestamp(value)
        text = (parsed + anonymizer._day_offset).isoformat(
            sep="T" if "T" in inner else " ", timespec="microseconds" if "." in inner else "seconds")
        if inner.endswith("Z"):
            text = text.replace("+00:00", "Z")
        return f'"{text}"' if quoted else text
    return anonymizer._jitter_timestamp(value)


def _discord_attachments(anonymizer: "Anonymizer", value: Any) -> Any:
    """The Attachments cell: each link rebuilt with fake ids and file name,
    keeping its extension; an empty cell stays empty."""
    if not isinstance(value, str) or not value.strip():
        return value
    links = []
    for link in value.split():
        match = _DISCORD_ATTACHMENT_RE.match(link)
        suffix = Path(match.group(3)).suffix.lower() if match else Path(link.split("?")[0]).suffix.lower()
        channel, attachment = (match.group(1), match.group(2)) if match else ("0", link)
        links.append("https://cdn.discordapp.com/attachments/{}/{}/{}{}".format(
            _discord_snowflake(anonymizer, channel), _discord_snowflake(anonymizer, attachment),
            anonymizer._faker.word(), suffix))
    return " ".join(links)


def _discord_value(anonymizer: "Anonymizer", key: str, value: Any) -> Any:
    """One value of Discord's package, by its key and shape
    (discord.anonymization_kind): ids replaced the same way everywhere,
    dates shifted in their own format, Discord's vocabulary and numbers kept,
    names replaced -- so the copy still joins a message to its channel and
    its server, and the telemetry still says which event it is."""
    if isinstance(value, (dict, list)):
        return _GENERIC
    kind = discord.anonymization_kind(key if isinstance(key, str) else "", value)
    if kind in ("keep", "number"):
        return value
    if kind == "date":
        return _discord_date(anonymizer, value)
    if kind == "snowflake":
        return _discord_snowflake(anonymizer, value)
    if kind == "attachments":
        return _discord_attachments(anonymizer, value)
    if kind == "person" and isinstance(value, str):
        return anonymizer._pseudo_name(value)
    if kind == "label" and isinstance(value, str):
        return _discord_label(anonymizer, value)
    if kind == "index_name":
        template, names = discord.index_name_parts(value)
        return template.format(*(
            anonymizer._pseudo_name(name) if part == "person" else _discord_label(anonymizer, name)
            for part, name in names
        ))
    return _GENERIC


def _discord_key(anonymizer: "Anonymizer", key: Any) -> Any:
    """An id used as a key (Messages/index.json, the settings' servers) is
    replaced like the id itself; a link used as one (the favorite GIFs, keyed
    by their address) by a made-up link."""
    if isinstance(key, str) and discord.SNOWFLAKE_RE.match(key):
        return _discord_snowflake(anonymizer, key)
    if isinstance(key, str) and key.startswith(("http://", "https://")):
        return anonymizer._remember("url:" + key, anonymizer._faker.url)
    return key


def _doctolib_value(anonymizer: "Anonymizer", key: str, value: Any) -> Any:
    """One value of Doctolib's JSON files (a profile's health profile and
    reminders), by its key (doctolib.json_anonymization_kind): dates shifted,
    the biological sex kept, a reminder's title replaced the same way
    throughout; the rest (ids, any other text) left to the generic rules."""
    kind = doctolib.json_anonymization_kind(key) if isinstance(key, str) else None
    if kind is None or isinstance(value, (dict, list)) or value is None:
        return _GENERIC
    if kind == "date":
        return anonymizer._jitter_timestamp(value)
    if kind == "enum":
        return value if isinstance(value, str) and len(value) <= 2 and value.isalpha() else anonymizer._pseudo_text(str(value))
    if kind == "label" and isinstance(value, str):
        return anonymizer._remember("label:" + value.strip().casefold(),
                                    lambda: anonymizer._faker.sentence(nb_words=5).rstrip("."))
    return _GENERIC


def _vinted_value(anonymizer: "Anonymizer", key: str, value: Any) -> Any:
    """A Vinted page's microdata value (app/importers/vinted.py), by its
    itemprop: the export's own vocabulary -- "Aucune donnée", which tells a
    sale from a purchase, "Toi", a status, a size, a brand -- is kept; a login
    is replaced by the same fake one everywhere, so the owner is still told
    apart from the members they dealt with."""
    if not isinstance(value, str):
        return _GENERIC
    text = " ".join(value.split())
    if text in vinted.KEPT_VALUES:
        return value
    if key in vinted.LOGIN_PROPS:
        return anonymizer._remember("vinted-login:" + text, anonymizer._faker.user_name)
    if key in vinted.VOCABULARY_PROPS and len(text) <= 40 and not any(c.isdigit() for c in text) or (
            key in ("rating", "views_count", "favourite_count", "system_message_count") and text.isdigit()):
        return value
    return _GENERIC


_JSON_VALUE_RULES = {"booking": _booking_value, "airbnb": _airbnb_value, "discord": _discord_value,
                     "doctolib": _doctolib_value, "vinted": _vinted_value}
_JSON_KEY_RULES = {"discord": _discord_key}
_DISCORD_DIR_RE = re.compile(r"^(c?)(\d{15,21})$")


_MONEY_NUMBER_RE = re.compile(r"\d[\d.,]*\d|\d")


def _anonymize_aliexpress_cell(anonymizer: Anonymizer, column: str, value: str) -> str:
    """One cell of AliExpress's workbook, by what its column is
    (aliexpress.anonymization_kind); any other column is free text."""
    kind = aliexpress.anonymization_kind(column)
    if kind == "keep":
        return value
    if kind == "id":
        return anonymizer._pseudo_id(value)
    if kind == "date":
        return str(anonymizer._jitter_timestamp(value))
    if kind == "amount":
        return anonymizer._pseudo_amount(value)
    if kind == "money":
        return _MONEY_NUMBER_RE.sub(lambda m: anonymizer._pseudo_amount(m.group().replace(",", ".")), value)
    return anonymizer.walk(column, value) if column else anonymizer._pseudo_text(value)


def _anonymize_aliexpress_workbook(anonymizer: Anonymizer, path: Path) -> bytes:
    """AliExpress's export is one .xlsx workbook: each sheet keeps its header
    row (column names are structural) and has every data cell anonymized by
    what its column is -- see aliexpress.anonymization_kind for why the
    generic CSV rule would not do. Written back as an .xlsx, so the copy still
    imports as AliExpress."""
    sheets = {}
    for name, rows in xlsx.read_sheets(path).items():
        out, header = [], None
        for row in rows:
            if header is None:
                out.append(row)
                if any(cell.strip() for cell in row):
                    header = [cell.strip() for cell in row]
                continue
            out.append([
                _anonymize_aliexpress_cell(anonymizer, header[i] if i < len(header) else "", cell) if cell else cell
                for i, cell in enumerate(row)
            ])
        sheets[name] = out
    return xlsx.write_workbook(sheets)


# ────────────────────────────────────────────────
# HTML (Vinted's export is a set of HTML pages, one per category)
# ────────────────────────────────────────────────

HTML_EXTENSIONS = {".html", ".htm"}
# Elements whose text is a label of the export's layout (a column name, a
# section title), not the person's data: kept, so the anonymized copy still
# tells which value is which -- exactly what an importer has to match on.
# Everything else is default-deny, like JSON values.
HTML_LABEL_TAGS = {"title", "h1", "h2", "h3", "h4", "h5", "h6", "th", "caption", "legend", "label", "dt"}
# Attributes that only describe the layout; any other one (href, src, alt,
# title, value, content, data-*...) can carry personal data and is replaced.
HTML_LAYOUT_ATTRIBUTES = {
    "class", "style", "type", "colspan", "rowspan", "scope", "lang", "dir", "charset", "rel",
    "width", "height", "align", "valign", "border", "cellpadding", "cellspacing", "http-equiv", "media",
    # Microdata: itemprop names a field, the way a key does in JSON (Vinted
    # writes every value as <span itemprop="..."> or <meta itemprop content>).
    "itemprop", "itemscope", "itemtype",
}
# <meta name="..." content="...">: the content is kept for these only.
HTML_META_KEPT = {"viewport", "charset", "color-scheme"}
_HTML_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_HTML_LONG_ID_RE = re.compile(r"^\d{6,}$")
# "12,50 €", "€12.50", "-3.00 EUR", "1 234,00 €": a number with an optional
# currency on either side. The currency is kept, the number replaced.
_HTML_AMOUNT_RE = re.compile(
    r"^(?P<pre>[-+]?\s*(?:[€$£]|EUR|USD|GBP)?\s*)(?P<num>\d[\d\s.,\u202f\u00a0]*\d|\d)(?P<post>\s*(?:[€$£]|EUR|USD|GBP)?)$",
    re.IGNORECASE,
)
# "2024-03-12", "2024-03-12 14:33:00 +0100" (Vinted), "2024-11-10T18:15:27.000Z":
# the date part is shifted, the rest (separator, fraction, zone) written back as is.
_HTML_ISO_DATE_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})(?:(?P<sep>[T ])(?P<time>\d{2}:\d{2}(?::\d{2})?)(?P<frac>\.\d+)?)?"
    r"(?P<zone> ?(?:Z|[+-]\d{2}:?\d{2}|UTC))?$"
)
_HTML_FR_DATE_RE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})(?: (\d{2}):(\d{2})(?::(\d{2}))?)?$")


def _html_text(anonymizer: Anonymizer, text: str) -> str:
    """One text node of a page: a date is shifted, an amount or an id gets a
    fake one of the same shape, an e-mail a fake address, anything else a
    sentence of about the same length. Surrounding whitespace is kept."""
    stripped = text.strip()
    if not stripped:
        return text
    lead = text[:len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    return lead + _html_value(anonymizer, stripped) + trail


def _html_value(anonymizer: Anonymizer, value: str) -> str:
    match = _HTML_ISO_DATE_RE.match(value)
    if match:
        time = match.group("time")
        fmt = "%Y-%m-%d" + ((match.group("sep") + ("%H:%M:%S" if time.count(":") == 2 else "%H:%M")) if time else "")
        try:
            dt = datetime.strptime(match.group("date") + (match.group("sep") + time if time else ""), fmt)
        except ValueError:
            return anonymizer._pseudo_text(value)
        return (dt + anonymizer._day_offset).strftime(fmt) + (match.group("frac") or "") + (match.group("zone") or "")
    match = _HTML_FR_DATE_RE.match(value)
    if match:
        day, month, year, hour, minute, second = match.groups()
        try:
            dt = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0))
        except ValueError:
            dt = None  # not day/month: maybe month/day, below
        if dt is not None:
            fmt = "%d/%m/%Y" + (" %H:%M" if hour else "") + (":%S" if second else "")
            return (dt + anonymizer._day_offset).strftime(fmt)
    text_date = anonymizer._shift_text_date(value)
    if text_date:
        return text_date
    if _HTML_EMAIL_RE.match(value):
        return anonymizer._pseudo_contact("email", value)
    if re.match(r"^(19|20)\d{2}$", value):
        return anonymizer._jitter_timestamp(value)  # a bare year, shifted with the dates
    if _HTML_LONG_ID_RE.match(value):
        return anonymizer._pseudo_id(value)
    match = _HTML_AMOUNT_RE.match(value)
    if match:
        number = match.group("num")
        compact = re.sub(r"[\s\u202f\u00a0]", "", number)
        # A French decimal comma ("12,50") reads as a decimal point.
        decimal_comma = re.search(r",\d{1,2}$", compact) is not None
        plain = compact.replace(".", "").replace(",", ".") if decimal_comma else compact.replace(",", "")
        fake = anonymizer._pseudo_amount(plain)
        decimals = len(plain.partition(".")[2])
        if not re.fullmatch(r"\d+(\.\d+)?", fake):
            return fake  # not a number after all (an IP address...): a sentence
        if decimals and "." in fake:
            # As many decimals as the page wrote ("4.5 EUR" stays one), never 0.
            fake = f"{max(float(fake), 10 ** -decimals):.{decimals}f}"
        whole, _, cents = fake.partition(".")
        # The page's own thousands separator ("1 234,00", "1,234.00"), if any.
        decimal_mark = "," if decimal_comma else "."
        integer_part = number.rsplit(decimal_mark, 1)[0] if cents else number
        group = re.search(r"\d([^\d])\d{3}$", integer_part.strip())
        if group and group.group(1) != decimal_mark:
            whole = f"{int(whole):,}".replace(",", group.group(1))
        fake = whole + (decimal_mark + cents if cents else "")
        return match.group("pre") + fake + match.group("post")
    return anonymizer._pseudo_text(value)


def _html_attribute(anonymizer: Anonymizer, paths: PathAnonymizer, name: str, value: str) -> str:
    if name in ("href", "src"):
        if value.startswith("#"):
            return value
        if not re.match(r"^[a-z][a-z0-9+.-]*:", value, re.IGNORECASE):
            # A link to another file of the export (a photo, an invoice):
            # renamed like the file itself, so it still resolves.
            return paths.rename_relpath(value)
        if value.lower().startswith("mailto:"):
            return "mailto:" + anonymizer._pseudo_contact("email", value[7:])
        return anonymizer._remember(value, lambda: anonymizer._faker.url())
    return _html_value(anonymizer, value) if value.strip() else value


def _html_microdata(anonymizer: Anonymizer, element, text: str) -> Optional[str]:
    """A platform's own rule for the value of a microdata field (its itemprop
    is the key, as in JSON), or None to leave it to the generic HTML rules."""
    key = element.get("itemprop")
    if not key or anonymizer._json_rule is None or not text.strip():
        return None
    replaced = anonymizer._json_rule(anonymizer, key, text.strip())
    if replaced is _GENERIC:
        return None
    return text[:len(text) - len(text.lstrip())] + replaced + text[len(text.rstrip()):]


def _anonymize_html(anonymizer: Anonymizer, paths: PathAnonymizer, data: bytes) -> bytes:
    """Same page, same tags, same labels (column names, titles): every piece
    of text that is not a label, and every attribute that is not layout, is
    replaced -- the default-deny model of JSON values, applied to a page."""
    if not data.strip():
        return b""
    tree = lxml.html.parse(io.BytesIO(data))
    root = tree.getroot()
    if root is None:
        return b""
    for element in root.iter():
        if isinstance(element, etree._Comment):
            element.text = ""
            if element.tail:
                element.tail = _html_text(anonymizer, element.tail)
            continue
        if not isinstance(element.tag, str):
            continue
        tag = element.tag.lower()
        if tag == "script":
            element.text = ""
        elif tag != "style" and element.text and tag not in HTML_LABEL_TAGS:
            element.text = _html_microdata(anonymizer, element, element.text) or _html_text(anonymizer, element.text)
        if element.tail:
            # A tail belongs to the parent's content, so it is the parent's
            # tag that says whether it is a label.
            parent = element.getparent()
            parent_tag = parent.tag.lower() if parent is not None and isinstance(parent.tag, str) else ""
            if parent_tag not in HTML_LABEL_TAGS:
                element.tail = _html_text(anonymizer, element.tail)
        is_kept_meta = tag == "meta" and (element.get("name") or "").lower() in HTML_META_KEPT
        for name, value in list(element.attrib.items()):
            if name.lower() in HTML_LAYOUT_ATTRIBUTES or (is_kept_meta and name.lower() == "content"):
                continue
            if tag == "meta" and name.lower() == "name":
                continue
            if tag == "meta" and name.lower() == "content":
                kept = _html_microdata(anonymizer, element, value)
                if kept is not None:
                    element.set(name, kept)
                    continue
            element.set(name, _html_attribute(anonymizer, paths, name.lower(), value))
    return lxml.html.tostring(tree, encoding="utf-8", doctype=tree.docinfo.doctype)


def _new_relpath(anonymizer: Anonymizer, paths: PathAnonymizer, rel: str, source_key: Optional[str]) -> str:
    new_rel = paths.rename_relpath(rel)
    if source_key == "linkedin":
        # LinkedIn's Complete export names its activity files after the
        # member's id ("Shares_387121575.csv"): replaced like any identifier,
        # the same fake id on every file.
        new_rel = linkedin.MEMBER_ID_SUFFIX_RE.sub(lambda m: "_" + anonymizer._pseudo_id(m.group()[1:]), new_rel)
    if source_key == "doctolib":
        # private_data_export_<account id>/, patient_<profile id>/: the same
        # fake id as in the files that name them (consents.csv).
        parts = new_rel.split("/")
        for i, part in enumerate(parts[:-1]):
            match = doctolib.DIR_ID_RE.match(part)
            if match:
                parts[i] = match.group(1) + str(anonymizer._pseudo_id(match.group(2)))
        new_rel = "/".join(parts)
    if source_key == "discord":
        # Messages/c<channel id>/, Servers/<server id>/: the same fake id as
        # in the files that name them.
        parts = new_rel.split("/")
        for i, part in enumerate(parts[:-1]):
            match = _DISCORD_DIR_RE.match(part)
            if match:
                parts[i] = match.group(1) + _discord_snowflake(anonymizer, match.group(2))
        new_rel = "/".join(parts)
    return new_rel


class FileTooLarge(Exception):
    """A file over MAX_IN_MEMORY_FILE_BYTES that cannot be rewritten line by
    line: it is left empty, and the warnings say so."""


def _is_json_lines(path: Path) -> bool:
    """A file whose first two lines are each a JSON object on its own. A
    regular, indented document opens with a lone "{" or "[", which is not one;
    a minified one is a single line, longer than a line is allowed to be."""
    with open(path, "rb") as f:
        for _ in range(2):
            line = f.readline(_MAX_JSON_LINE_BYTES)
            if not line.endswith(b"\n") and len(line) >= _MAX_JSON_LINE_BYTES:
                return False
            try:
                if not isinstance(json.loads(line), dict):
                    return False
            except ValueError:
                return False
    return True


def _anonymize_json_lines(zf: zipfile.ZipFile, anonymizer: Anonymizer, path: Path, new_rel: str) -> Optional[str]:
    """Rewrite a JSON Lines file one line at a time, keeping its first
    MAX_JSON_LINES lines, and for an event log the first
    MAX_JSON_LINES_PER_EVENT_TYPE lines of every "event_type" too. Returns a
    note when lines were left out."""
    kept = total = 0
    per_type: dict = {}
    with open(path, "r", encoding="utf-8", errors="replace") as src, \
            zf.open(new_rel, "w", force_zip64=True) as out:
        for line in src:
            if not line.strip():
                continue
            total += 1
            match = _EVENT_TYPE_RE.search(line)
            event_type = match.group(1) if match else None
            seen = per_type.get(event_type, 0)
            if kept >= MAX_JSON_LINES and (event_type is None or seen >= MAX_JSON_LINES_PER_EVENT_TYPE):
                continue  # still counted, for the note
            per_type[event_type] = seen + 1
            try:
                record = json.loads(line)
            except ValueError:
                continue
            out.write((json.dumps(anonymizer.walk("", record), ensure_ascii=False) + "\n").encode("utf-8"))
            kept += 1
    if total > kept:
        return f"{new_rel}: {kept} lignes gardées sur {total}"
    return None


def _anonymize_one_file(zf: zipfile.ZipFile, anonymizer: Anonymizer, paths: PathAnonymizer, root: Path, path: Path,
                        source_key: Optional[str] = None) -> Optional[str]:
    """Write `path`'s anonymized copy into `zf`. Returns a note when the copy
    is only part of the file (see _anonymize_json_lines)."""
    rel = path.relative_to(root).as_posix()
    new_rel = _new_relpath(anonymizer, paths, rel, source_key)
    suffix = path.suffix.lower()

    if suffix == ".json" and _is_json_lines(path):
        return _anonymize_json_lines(zf, anonymizer, path, new_rel)

    if suffix in (".json", ".csv") and path.stat().st_size > MAX_IN_MEMORY_FILE_BYTES:
        raise FileTooLarge(
            f"{path.stat().st_size // (1024 * 1024)} Mo, trop gros pour être anonymisé en mémoire : laissé vide"
        )

    if suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            zf.writestr(new_rel, b"")
            return

        # Google Photos sidecars resolve their sibling media file by
        # exact filename match on "title". Filenames are never
        # renamed, so "title" must be preserved verbatim too, or the
        # anonymized copy stops resolving its own photos.
        if path.name.endswith(".supplemental-metadata.json") and isinstance(data, dict) and "title" in data:
            data = dict(data)
            real_title = data.pop("title")
            scrubbed = anonymizer.walk("", data)
            scrubbed["title"] = real_title
        else:
            scrubbed = anonymizer.walk("", data)

        zf.writestr(new_rel, json.dumps(scrubbed, ensure_ascii=False, indent=2))
        return

    if suffix in MEDIA_EXTENSIONS:
        zf.writestr(new_rel, PLACEHOLDER_MEDIA_BYTES)
        return

    if suffix in HTML_EXTENSIONS:
        if path.stat().st_size > MAX_IN_MEMORY_FILE_BYTES:
            raise FileTooLarge(
                f"{path.stat().st_size // (1024 * 1024)} Mo, trop gros pour être anonymisé en mémoire : laissé vide"
            )
        zf.writestr(new_rel, _anonymize_html(anonymizer, paths, path.read_bytes()))
        return

    if suffix == ".csv":
        try:
            escapechar = linkedin.csv_escapechar(path) if source_key == "linkedin" else None
            # Zalando's orders-products.csv has no header row: its first line is
            # an order line, so the column names have to come from the importer.
            header = zalando.csv_header_for(path) if source_key == "zalando" else None
            rule = _CSV_CELL_RULES.get(source_key or "")
            cell_rule = (lambda col, val: rule(anonymizer, col, val)) if rule else None
            zf.writestr(new_rel, _anonymize_csv(
                anonymizer, path.read_text(encoding="utf-8", errors="replace"), escapechar, header, cell_rule,
            ))
            return
        except Exception:
            pass

    if suffix == ".xlsx" and source_key == "aliexpress" and aliexpress.is_workbook(path):
        try:
            zf.writestr(new_rel, _anonymize_aliexpress_workbook(anonymizer, path))
            return
        except Exception:
            pass

    # Unknown file type (including .txt/.pdf, and large binary archives
    # like a Gmail .mbox export, all of which can carry large amounts of
    # free-form personal content): keep the entry so folder layout /
    # detect() heuristics still work, but never carry its real content --
    # and never read it either, since an .mbox can be many gigabytes.
    zf.writestr(new_rel, b"")


def anonymize_export(root: Path, dest_zip: Path, source_key: Optional[str] = None) -> list[str]:
    """Returns the (relative path, error) pairs for any file that could not
    be anonymized -- one bad/huge/oddly-encoded file used to abort the whole
    job with no partial result and, worse, no visible reason (the exception
    was recorded to a `.error` marker on disk that the UI never displayed).
    Now a single problem file is skipped -- written empty, the safe default
    for anything we can't confidently process -- rather than losing the rest
    of a potentially very large, slow-to-regenerate archive."""
    corrupt_encoding = source_key in ("facebook", "instagram")
    paths = PathAnonymizer(Faker("fr_FR"))
    anonymizer = Anonymizer(paths, corrupt_encoding=corrupt_encoding,
                            json_rule=_JSON_VALUE_RULES.get(source_key or ""),
                            key_rule=_JSON_KEY_RULES.get(source_key or ""))
    failures: list[str] = []

    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in root.rglob("*"):
            if path.is_dir():
                continue
            try:
                note = _anonymize_one_file(zf, anonymizer, paths, root, path, source_key)
                if note:
                    failures.append(note)
            except Exception as exc:
                rel = path.relative_to(root).as_posix()
                failures.append(f"{rel}: {exc}")
                try:
                    zf.writestr(_new_relpath(anonymizer, paths, rel, source_key), b"")
                except Exception:
                    pass

    return failures


# ────────────────────────────────────────────────
# Background job + on-disk state (no DB schema needed: presence of the
# .building / .error / .zip marker files under data/anonymized/ IS the state)
# ────────────────────────────────────────────────

def claim(batch_id: int) -> bool:
    """Set the `.building` marker for a job about to start. False when one is
    running already: two jobs would write the same temporary file."""
    try:
        anonymized_artifact(batch_id, ".building").touch(exist_ok=False)
    except FileExistsError:
        return False
    return True


def run_anonymize_job(batch_id: int, extract_dir: Path, source_key: Optional[str]) -> None:
    building = anonymized_artifact(batch_id, ".building")
    error = anonymized_artifact(batch_id, ".error")
    warnings = anonymized_artifact(batch_id, ".warnings")
    zip_path = anonymized_artifact(batch_id, ".zip")
    tmp_path = anonymized_artifact(batch_id, ".zip.tmp")

    error.unlink(missing_ok=True)
    warnings.unlink(missing_ok=True)
    building.touch()
    try:
        failures = anonymize_export(extract_dir, tmp_path, source_key=source_key)
        tmp_path.replace(zip_path)
        if failures:
            # The job still succeeded (a usable archive exists) -- these are
            # just the files that got skipped/emptied instead of properly
            # anonymized, kept around so a "ready" result can still explain
            # why it might be missing something instead of looking perfect.
            warnings.write_text("\n".join(failures)[:20000], encoding="utf-8")
    except Exception:
        import traceback
        tmp_path.unlink(missing_ok=True)
        error.write_text(traceback.format_exc()[-4000:], encoding="utf-8")
    finally:
        building.unlink(missing_ok=True)


INTERRUPTED_ANONYMIZE = ("L'anonymisation a été interrompue par un redémarrage de l'application "
                         "(sur un très gros export, souvent faute de mémoire). Vous pouvez la relancer.")


def recover_interrupted_jobs() -> int:
    """Run once at startup, like processing.recover_interrupted_imports: an
    anonymization runs in a background task of this process, so a `.building`
    marker left on disk is one a restart (a redeploy, a crash) cut off. Left
    there, the page would show "en cours" and poll forever, with no way to
    start it again. It becomes an error instead. Returns how many were."""
    recovered = 0
    try:
        for building in anonymized_dir().glob("*.building"):
            batch_id = building.name[: -len(".building")]
            if not batch_id.isdigit():
                continue
            anonymized_artifact(int(batch_id), ".zip.tmp").unlink(missing_ok=True)
            anonymized_artifact(int(batch_id), ".error").write_text(INTERRUPTED_ANONYMIZE, encoding="utf-8")
            building.unlink(missing_ok=True)
            logger.warning("Anonymization of batch %s was cut off by a restart: marked interrupted", batch_id)
            recovered += 1
    except Exception:
        # Never keep the app from starting over this.
        logger.exception("Could not recover the anonymizations interrupted by a restart")
    return recovered


def get_state(batch_id: int) -> str:
    if anonymized_artifact(batch_id, ".building").exists():
        return "building"
    if anonymized_artifact(batch_id, ".error").exists():
        return "error"
    if anonymized_artifact(batch_id, ".zip").exists():
        return "ready"
    return "none"


def get_error_detail(batch_id: int) -> Optional[str]:
    path = anonymized_artifact(batch_id, ".error")
    return path.read_text(encoding="utf-8") if path.exists() else None


def get_warnings(batch_id: int) -> Optional[str]:
    path = anonymized_artifact(batch_id, ".warnings")
    return path.read_text(encoding="utf-8") if path.exists() else None


def delete_artifacts(batch_id: int) -> None:
    for suffix in (".zip", ".zip.tmp", ".building", ".error", ".warnings"):
        anonymized_artifact(batch_id, suffix).unlink(missing_ok=True)
