# Takeback – personal data archive

Import, parse and browse the "download your data" exports the platforms give
you (Facebook, Instagram, Google Takeout, Amazon, LinkedIn, Seazon, Zalando,
Reddit, AliExpress, Netflix, Uber, Booking.com, Airbnb, Discord, Doctolib, Vinted, and more to come) — a single self-hosted app.

## Scope

Takeback reads the **"Download your data" archives** platforms provide, turns
them into a clean, de-duplicated history per platform you can browse in the app
and, **optionally**, pushes numbers drawn from that data into InfluxDB so you
can cross them with everything else in Grafana ([InfluxDB
export](#influxdb-export-grafana)). Without InfluxDB the app is complete.

Takeback calls no service's API (no live sync, no stored platform credentials),
does not gather data from other tools, and does no analysis of its own: that is
Grafana's job.

Where a new source goes:

| The source is... | It goes... | Examples |
|---|---|---|
| a platform's whole "your data" archive: many categories, text, made to be browsed | into Takeback, as an import module | Meta, Google Takeout, Amazon (Kindle and Audible included), LinkedIn, Seazon, Zalando, Reddit, AliExpress, Netflix, Uber, Booking.com, Airbnb, Discord, Doctolib, Vinted, the Spotify export |
| measurements to plot or cross-reference, from the source's API and/or its export file | into a dedicated sync tool, which writes to InfluxDB | Renpho, Whoop, MyTherapy, MyFitnessPal, Audiobookshelf (see [Tributary](https://github.com/vchatela-org/tributary)) |
| a tool that already has its own storage and interface | nowhere: it stays as it is | garmin-grafana, Tautulli, Your Spotify |

Manual or automatic is not the dividing line, only how data arrives; three
rules settle the rest:

1. **One writer per series.** A source with an API and a richer export goes
   entirely through the same tool: both fill the same series and must be
   merged. A Whoop export therefore ships with the Whoop API, never to
   Takeback.
2. **Takeback sends a measurement only if no dedicated tool provides it.**
   Kindle sessions exist only in Amazon's archive, so Takeback sends them. If
   Amazon ever opened a reading API, the dedicated tool would take over and
   Takeback would stop sending them.
3. **A maintained tool already exists for the source? Use it.** A connector is
   written only for a source that has none.

## Screenshots

Captured from the running app on a synthetic dataset (fake orders and
conversations, no real data).

| | |
|---|---|
| ![Home](docs/screenshots/home.png) | ![Imports](docs/screenshots/imports.png) |
| **Home**: one card per platform | **Imports**: drop the `.zip` archives |
| ![Amazon purchases](docs/screenshots/amazon-purchases.png) | ![Facebook messaging](docs/screenshots/facebook-messaging.png) |
| **Amazon**: spending by department over time | **Facebook**: messages sent and received |

## Running it

```bash
# 1. Create a virtual environment
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # Linux/macOS

# 2. Install dependencies
pip install -r requirements.txt

# 3. (Optional) Copy the config
copy .env.example .env

# 4. Run
uvicorn app.main:app --reload
```

The app is then available on http://localhost:8000
The API documentation (Swagger, not linked from the UI): http://localhost:8000/docs

### Protecting it

By default there is no authentication: every visitor sees every imported item.
Run it **locally**, **behind an auth proxy** (Authelia, Authentik,
oauth2-proxy, an nginx `auth_basic` block…), or turn on the built-in login if
it listens on anything but `localhost`. An archive you import is your entire
history with a platform — treat the app as being as sensitive as the exports
you feed it.

| Setup | What to set | Pages | `/api/` |
|---|---|---|---|
| Local only | nothing | open | open |
| Built-in login | username + password | login page | signed-in browser |
| Built-in login + scripts | username + password + API key | login page | signed-in browser, or the key (read only) |
| Auth proxy | nothing | the proxy | the proxy, scripts included if it signs machines in |
| Auth proxy + API key | API key | the proxy | the key only (read only) |

All of it goes through the environment:

| Variable | Effect |
|---|---|
| `TAKEBACK_AUTH_USERNAME`, `TAKEBACK_AUTH_PASSWORD` | A login page guards every page, the imported files (`/media`), the API and its docs. Set both or neither: the app refuses to start with only one. |
| `TAKEBACK_API_KEY` | Lets a script **read** `/api/` with `Authorization: Bearer <key>`. It can't import, delete, or open the pages. Works with the login or without it. |

**Behind an auth proxy** (Authentik, Authelia, oauth2-proxy…), leave the
built-in login off, or visitors sign in twice. The proxy decides who gets in;
Takeback reads no identity header from it, so make sure the app can't be
reached around it. Scripts have two ways in, one or the other since both use
the `Authorization` header:

- **The proxy signs them in**, if it can authenticate machines (Authentik: a
  service account's app password as HTTP basic auth, or a `client_credentials`
  token). Nothing to set in Takeback. The script gets all of `/api/`, imports
  and deletions included.
- **Takeback's key**, read only. Set `TAKEBACK_API_KEY` **first**, then let the
  `/api/` prefix, and nothing else, skip the proxy's sign-in: without the key,
  `/api/` would be open. With the key set and no login, `/api/` is read-only
  for everyone; the pages don't use it, so importing and deleting from them
  still work.

With the built-in login, a session lasts 30 days; changing the password signs
every browser out. Five failed attempts from one address pause its logins for a
minute (behind a reverse proxy, that address is the proxy's unless uvicorn is
told to trust its headers). The login does not replace HTTPS: the password
travels in the form.

### Docker

```bash
mkdir -p data   # the container runs as uid 1000 and must be able to write here
docker compose up -d
```

The app is then available on http://localhost:8010.
The SQLite database and the extracted exports are persisted in `./data`
(`data/db/`, `data/uploads/`, `data/imports/`). The container runs as the
unprivileged user `takeback` (uid/gid 1000); if `./data` was created by an
earlier container that ran as root, hand it over once with
`sudo chown -R 1000:1000 data`.

Imports run inside the app's process. An import still running when the app
restarts (a redeploy, a crash) is marked interrupted at the next start, and
its page offers to pick it up: **Reprendre l'import** starts it over from the
zips it had received, without uploading them again; an interrupted
re-analysis can simply be run again. An import being extracted or analysed
cannot be deleted until it ends; deleting an import also removes the zips it
had received.

## Usage

1. On the **Imports** page, drop the `.zip` archive downloaded from Amazon,
   Facebook, Instagram (JSON format), Google Takeout, LinkedIn, Seazon, Zalando,
   Reddit, AliExpress, Netflix, Uber, Booking.com, Airbnb, Discord, Doctolib or Vinted. For an export split across several zips (common for Facebook on
   large accounts), select them all at once: each file is sent in its own
   request (rather than one multi-gigabyte bundle) via `/imports/start` →
   `/imports/{id}/upload-file` × N → `/imports/{id}/finalize`, so nothing
   depends on a single very large upload that could hit a network limit.
   An **encrypted archive** (Doctolib e-mails its export as an AES zip, the
   password in a separate message) takes its password in the form's
   *Mot de passe de l'archive* field, sent with `/finalize` (or as the
   `password` form field of `POST /api/imports/`). Forgotten or mistyped, the
   import stops with its zips kept, and its page asks for the password to
   resume from them. The password only reaches the extraction: it is never
   stored or logged.
2. The app extracts the archive (every zip merged into one directory),
   detects the matching import module automatically, then parses the content in
   a background job (the status updates live on the import's page).
3. The data is then browsed **by platform** (`/p/amazon`, `/p/facebook`...),
   across every import of that platform: an export imported every year adds to
   the same history, with the same dashboards, rather than opening a new
   analysis per file.

## One platform, several imports (deduplication)

Each export from a platform contains **the account's whole history** up to its
date, not only what changed since the previous one: importing Amazon's 2024
export and then its 2025 one brings every order from before 2024 a second time.
The per-platform views therefore count each item once (`app/dedup.py`):

- every item gets a **fingerprint** computed from its normalised columns (type,
  category, date, title, content, author, context, structured fields) — not from
  the raw JSON, which a later export can enrich with columns without the item
  changing;
- fields that legitimately change from one export to the next for the same item
  (an order's status going "Shipped" → "Closed", a shipping date, a pinned Keep
  note, a LinkedIn contact's current company, an accepted endorsement, a Reddit
  vote withdrawn…) are
  excluded from the fingerprint (`dedup.VOLATILE_FIELDS`), as is the date of an
  item dated by its last occurrence (a LinkedIn Learning course, dated by its
  last view: `dedup.VOLATILE_TIMESTAMP_TYPES`); that list is indexed by **source
  and type** (`dedup.VOLATILE_FIELDS_BY_SOURCE`) because the same type can be
  exported differently per platform: where Amazon writes a complete order as
  soon as it appears, Seazon fills it in over its life (tracking number at
  dispatch, review after delivery, refund after cancellation) — for Seazon only
  the type, the date and the order identifier (`context`) identify the record,
  every other field, the title and the content being left out (an Uber ride,
  tipped or refunded after the export, works the same way);
- so are the columns an importer fills from something other than the record
  itself (`dedup.VOLATILE_COLUMNS`): the current name of a conversation and its
  members, a Kindle title found elsewhere in the export;
- two strictly identical rows **within one import** remain two items (occurrence
  suffix `:2`, `:3`...): as many copies are kept as the import containing the
  most of them, never the sum;
- among the copies of one item, the one from the most recent import is kept
  (`items.is_duplicate = 0`), the others hidden from the platform views. Deleting
  or re-analysing an import re-elects the kept copies: deleting the 2025 export
  makes those of the 2024 export visible again.

An import still being parsed appears in its platform only once finished
(`is_duplicate` stays `NULL` until then). On the first start after the upgrade,
existing imports are fingerprinted automatically (a catch-up logged at
startup), and so are those of an older `dedup.SIGNATURE_VERSION`, raised
whenever a change here gives a stored item another fingerprint. An import's page says how many of its items appear in no other import,
and `/browse?batch_id=…` still browses one import alone, duplicates included.

## Anonymising an import to share it safely

Once an import has finished, its page offers **Generate an anonymised
version**: the app rebuilds the extracted archive identically (same tree, same
JSON schema) so it stays usable as a realistic test set, but its security model
is a **default deny-list**: every text value is treated as sensitive and
replaced, *except* a handful of technical fields the app itself needs to work:

- **every JSON text field** (name, content, title, description, address and any
  unrecognised field) → replaced by a coherent fake value (one person keeps the
  same fake name throughout the archive); no list of fields to leave alone
  exists — it is the other way round: only `uri` (a media path, rewritten
  coherently) and date fields (shifted by one offset, so chronological order is
  preserved) escape replacement;
- **folder and file names** (conversations, albums, contacts…) → replaced too,
  except the fixed category names specific to Facebook/Instagram/Google
  (`messages`, `inbox`, `Google Photos`...) and the file names import modules
  need to work (`your_posts_1.json`, `message_1.json`, `MyActivity.json`...);
- **`.html` pages** (Vinted's export is only HTML) → tags, layout attributes
  (`class`, `colspan`...), microdata field names (`itemprop`) and labels kept (`<title>`, headings, `<th>`, `<dt>`,
  `<label>`, `<caption>`), so the page still says which value is which; every
  other text and attribute replaced the JSON way: dates shifted in their own
  shape, amounts and ids replaced by others of the same shape (currency and
  thousands separator kept), e-mails by fake ones, the rest by sentences; links
  to another file of the export still point to it, other links become fake
  URLs; scripts and comments emptied;
- **`.txt`, `.pdf` and other unrecognised files** → their content emptied
  entirely, as a precaution, rather than partially filtered;
- **`.csv` files** → headers kept (structural), cells replaced; the "Notes:"
  preamble LinkedIn puts before the `Connections.csv` header is kept in its
  shape (the note itself replaced), so that the header stays a header;
- **photos/videos/audio** → replaced by a minimal file;
- **event logs** (a JSON object per line under a `.json` name: Discord's
  `Activity` telemetry runs to gigabytes) → rewritten line by line and cut to a
  sample: the first 5,000 lines, plus the first 10 of every `event_type`, so a
  rare event is still there; the warnings say how many lines were kept;
- **any other `.json`, `.csv` or `.html` over 128 MB** → emptied with a warning rather
  than read into memory.

Some platforms get rules of their own on top, so the copy still imports the
same way. Discord's: its ids are replaced by other ids, the same ones in values,
index keys and folder names (`Messages/c<id>/`), so a message still finds its
channel and server; dates are shifted in their own format; its vocabulary
(event and channel types, platforms, locales), counts written as text and empty
values are kept; channel, server and game names are replaced consistently.
Doctolib's: the account's and the profiles' ids are replaced by the same fake
ids in the folders named after them (`patient_<id>/`) and in `consents.csv`;
statuses, specialties and consent names are kept; practitioners, motives and
log sessions are replaced consistently; a log line's user agent loses the
phone's model and its URL keeps only its route-shaped parts.
Vinted's (HTML pages): its vocabulary is kept -- "Aucune donnée", which is how
a sale is told from a purchase, "Toi" signing the owner's messages, statuses,
sizes, brands, ratings -- and a login is replaced by the same fake login
everywhere, so the owner is still told apart from the members they dealt with.

The result is downloadable (`GET /imports/{id}/anonymize/download`) and can be
shared (support, development, an AI assistant) without exposing your real data.
See `app/anonymize.py`. This "everything is sensitive unless proven otherwise"
model is deliberate: a field the code does not know about must be anonymised by
default, never disclosed by omission.

An individual file that causes trouble (unexpected format, encoding) is emptied
and skipped rather than failing the whole job — on a very large export,
re-running the entire job for one offending file would be costly. If the job
fails anyway, or if files were skipped, the detail (the real error message / the
list of files concerned) is shown directly on the import's page, not only logged
server-side. An anonymisation cut off by a restart shows as an error at the
next start, ready to run again, instead of "in progress" forever.

## Hiding the screen while sharing it

To share your screen (a call, a demo) without exposing names or messages, the
**crossed-out eye** button at the bottom of the sidebar turns on hiding mode:

- page text (tables, lists and rankings, dates, names) is blurred;
- charts stay sharp so their shape can be shared, but without ticks or values,
  without a legend (series names) and without tooltips;
- data tables, the "Values" / "Table" toggles and opening an item's detail by
  clicking are disabled;
- the detail panel and the search field are blurred.

The sidebar stays usable. The setting is remembered in the browser
(`localStorage`) and survives navigation. It changes no data and does not
replace the export anonymisation above: it is a display-only mask, in the
browser.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `TAKEBACK_DATABASE_URL` | `sqlite:///./data/db/takeback.db` | Database URL |
| `TAKEBACK_DATA_DIR` | `./data` | Storage root (db / uploads / extracted imports) |
| `TAKEBACK_DEBUG` | `false` | Debug mode |
| `TAKEBACK_LANG` | `fr` | Language the UI is served in when the request asks for none (`fr`, `en`) |
| `TAKEBACK_AUTH_USERNAME`, `TAKEBACK_AUTH_PASSWORD` | — | Built-in login, both or neither (see [Protecting it](#protecting-it)) |
| `TAKEBACK_API_KEY` | — | Read-only key for `/api/`, with the login or behind an auth proxy |
| `TAKEBACK_INFLUXDB_URL` | — | InfluxDB 1.x to feed for Grafana (e.g. `http://influxdb:8086`); without it, no push |
| `TAKEBACK_INFLUXDB_USER` | — | `user` tag of every point (shared-database convention) |
| `TAKEBACK_INFLUXDB_AUTH_USER` | — | HTTP basic auth user, when InfluxDB has `auth-enabled` (set with the password, or neither) |
| `TAKEBACK_INFLUXDB_AUTH_PASSWORD` | — | Its password (sent as a Basic header, never in the URL) |
| `TAKEBACK_INFLUXDB_TZ` | `Europe/Paris` | Time zone of the `local_hour` / `local_weekday` fields, and of the Uber rides and orders (exported in local time) |
| `TAKEBACK_INFLUXDB_PUSH_HOUR` | `3` | Hour (UTC) of the daily full push |
| `TAKEBACK_INFLUXDB_CREATE_DATABASES` | `true` | Create missing databases (year-long shards). `CREATE DATABASE` needs InfluxDB admin: with HTTP auth on, set this to `false` and create a new database as an admin first. Until then, its points are left out (the push says so and ends in error) and the other databases are still written |

## REST API

The API stays available but is no longer surfaced in the interface. Without a
`batch_id`, `/api/items` returns the de-duplicated view (one copy per item, see
above).

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/imports` | List imports |
| GET | `/api/imports/{id}` | Import detail |
| POST | `/api/imports` | Create an import (multipart upload, one or several merged `.zip`) |
| DELETE | `/api/imports/{id}` | Delete an import and its data |
| POST | `/api/imports/{id}/reanalyze` | Re-run detection + parsing on the files already extracted, without re-uploading (409 while the import is in progress) |
| POST | `/api/imports/{id}/anonymize` | Start generating an anonymised version |
| GET | `/api/imports/{id}/anonymize` | Anonymisation state (`none`/`building`/`ready`/`error`) |
| GET | `/api/imports/{id}/anonymize/download` | Download the anonymised archive |
| GET | `/api/items` | Paginated search (`source`, `category`, `item_type`, `batch_id`, `q`, `date_from`, `date_to`) |
| GET | `/api/items/{id}` | Item detail (content, structured fields, media, raw JSON) |
| GET | `/api/sync/runs` | Latest pushes (`kind`, `limit`): status, result, counters |
| POST | `/api/sync/{kind}` | Run a configured push right away, in the background: `influxdb` (everything, `source=` one platform rebuilt, `rebuild=true` everything rebuilt) |
| GET | `/api/sync/influxdb/preview` | The points (line protocol) the InfluxDB push would write (`measurement`, `source`, `limit`), even without InfluxDB |

## InfluxDB export (Grafana)

Takeback stays the reference (books, sessions, library, the detail of every
item); Grafana receives enough to plot and **cross-reference** that data with
everything else (sleep, sport, health...). With `TAKEBACK_INFLUXDB_URL`, a push
(`app/sinks/influxdb.py`) writes into InfluxDB 1.x the points
`app/influx_export.py` builds, **one database per domain**:

| Database | Measurement | Items | Tags | Fields |
|---|---|---|---|---|
| `DigitalStats` | `item` | any dated item, all platforms | `source` (= platform), `category`, `item_type` | `count` (i) |
| `MediaStats` | `reading_session` | Kindle and Audible sessions | `source` (`kindle`/`audible`), `kind` (`ebook`/`audiobook`), `device` | `minutes` (f), `sessions` (i), `pages` (i, Kindle), `title` (s) |
| `MediaStats` | `book_finished` | finished Kindle books | `source`, `kind` | `count` (i), `title` (s) |
| `MediaStats` | `music_play` | songs played on YouTube Music (Google Takeout) | `source` (`youtube_music`), `kind` (`music`) | `plays` (i), `title` (s), `artist` (s) |
| `TravelStats` | `stay` | stays booked on Booking.com or Airbnb, at their arrival date (a cancelled booking is not one) | `source` (`booking`/`airbnb`), `kind` (`hotel`/`rental`), `country` (ISO code: `IT`, `FR`...), `purpose` (`leisure`/`business`, Booking.com only) | `nights` (i), `stays` (i), `guests` (i) |
| `ShoppingStats` | `purchase` | purchase lines (Amazon, Seazon, Zalando and AliExpress orders, digital, Audible, Netflix billed periods, Uber rides and Uber Eats orders, Airbnb reservations charged, Vinted articles bought) | `source`, `kind` (`retail`/`digital`/`audible`/`meal`/`fashion`/`marketplace`/`subscription`/`ride`/`food_delivery`/`lodging`/`secondhand`), `department`, `currency` | `amount` (f), `lines` (i), `orders` (i) |

A song played carries no duration: Google's export dates each play and stops
there. The Musique tab estimates one (a play lasts until the next one, within
8 minutes, else 3 min 30); InfluxDB gets the plays only.

On **every** point: the tags `platform` (the Takeback platform), `via=takeback`,
`user` (if configured) and `time_precision` (`second`, or `day` for an item
dated to the day only), and, except for the latter, the fields `local_hour` and
`local_weekday` (1 = Monday) in `TAKEBACK_INFLUXDB_TZ` — InfluxQL cannot convert
a time zone itself; these are what make "evening reading" possible
(`local_hour >= 20 OR local_hour < 3`).

Seazon orders are their own type (`seazon_order`, not Amazon's `order_item`):
they therefore arrive under `kind=meal`, with `department=Repas` (what their
importer names under "Catégorie") and `source=seazon` — enough to separate them
from Amazon in Grafana, `kind` and `source` both being tags. Zalando's are too
(`zalando_order`): they arrive under `kind=fashion`, with `department` set to
the shop the order was placed on ("Zalando" or "Zalando Privé", what its importer
names under "Boutique") and `source=zalando`. AliExpress's (`aliexpress_order`)
arrive under `kind=marketplace` and `source=aliexpress`; their export names no
product category, so `department` holds the currency the line was charged in
(`USD`/`EUR`, the same as the `currency` tag) — an AliExpress history mixes the
two, and its purchases page groups by currency for that reason. Netflix's billed
periods (`netflix_payment`) arrive under `kind=subscription` and
`source=netflix`, with `department` set to the plan paid for (what its importer
names under "Offre"), one per billed period although Netflix's export writes
each charge several times; a card check, a declined charge or a charge's other
rows are kept in the app as `netflix_billing_event` and sent nowhere. Uber's
rides (`uber_trip`, and `uber_cancellation_fee` for a ride cancelled for a fee)
arrive under `kind=ride` and `source=uber`, with `department` set to the product
taken ("UberX", "Green"...) and the amount in the city's currency (fare plus
tip); an Uber Eats order (`uber_eats_order`, its total, delivery and fees
included) arrives under `kind=food_delivery` with `department=Uber Eats`. No
address, city or restaurant leaves the app.

Booking.com's export gives no price at all: its stays are no purchase and go
to `TravelStats` instead, one point per stay at its arrival date, with its
nights. The country is the only place that leaves, as an ISO code; the city,
the property and its address stay in the app.

Airbnb's export does give what each reservation was charged: one
`airbnb_payment` per reservation charged, under `kind=lodging` with
`department=Hébergement`, dated when it was booked (a refund is a return,
not pushed, like the other platforms'). Its stays go to `TravelStats` as
`kind=rental`. A reservation names no place, so a stay has a country only
when a search was made for its exact dates; the listing and the city stay in
the app.

Vinted's export does not say who bought: an order's buyer and seller read
"Aucune donnée" on all but the newest. Its wallet line does -- a purchase
states what the wallet paid ("0.0 EUR" when the card did), a sale withholds it
-- so only purchases go to `ShoppingStats`, at their article price, under
`kind=secondhand`. Sales, payouts and cancelled orders stay in the app.

Doctolib's appointments get no series of their own: like any dated item they
are counted in `DigitalStats.item` (`item_type=doctolib_appointment`), and no
practitioner, specialty, motive or patient leaves the app.

Rules, all covered by `tests/test_influx_export.py`:

- **Privacy**: InfluxDB has no authentication, so Takeback belongs behind a
  login. Only numbers and low-cardinality tags leave; never a message, a
  search, a URL or a name. A text field exists only if a series declares it:
  book titles, nothing else (the test fails otherwise).
- **Fixed types**: InfluxDB 1.x refuses a point whose field changes type; every
  field is declared once (integer, float, text) and an undeclared field is an
  error.
- **Per-second aggregation**: a point is identified by measurement + tags +
  time, so an order's three lines, or two messages in the same second, would
  overwrite each other; they are summed into one point. `orders` counts each
  order once, in the first point holding it: the sum stays exact even for an
  order spanning two categories.
- **Times** are UTC on the way in (as in Takeback), except Uber's rides and
  orders, exported in local time and converted from `TAKEBACK_INFLUXDB_TZ`;
  items with no real date and duplicates from other imports are left out.

When: **two minutes after every start**, everything is rebuilt (a new version
may have changed a series: no point of the old shape is left); **after every
import, re-analysis or deletion**, for that platform only — its series are
wiped then rewritten, with no stale point; **daily** at
`TAKEBACK_INFLUXDB_PUSH_HOUR` everything is rewritten (a safety net); on demand
from the Imports page ("Push now", "Rebuild"). The wipe touches only
`via=takeback` series: a domain database other tools write to keeps their data
(`MediaStats` also receives, for example, the listening history a sync tool
writes there with `source=audiobookshelf`).
Missing databases are created with **year-long shards**: by default InfluxDB
creates one per week, i.e. 600 for a first push covering a few years; an
existing database is never modified.

The push runs in a background thread of the application (`app/scheduler.py`),
one job at a time, never at startup; every pass is recorded (`SyncRun`) and
shown on the Imports page. The application assumes a single instance (a single
SQLite database): two instances would each push.

### Adding a series

For a new correlation in Grafana: an entry in `SERIES`
(`app/influx_export.py`: database, measurement, item types, tags, fields and
their types), a test, a release. `GET /api/sync/influxdb/preview?measurement=…`
shows the points before any push. A new database also needs its datasource on
the Grafana side (one InfluxQL source per database).

## Contributing

Run the suite with `python -m pytest -q` (CI runs it on the Python version
pinned in the `Dockerfile`).

Pull requests opened by automation in this repository are authored by
**`vchatela-homelab-agents-org[bot]`**, the GitHub App the owner has installed
on the `vchatela-org` organisation. The bot is a distinct author from the
maintainer who owns every path (`.github/CODEOWNERS`), so agent work goes
through the normal `main: review by owner` ruleset: the maintainer reviews and
approves, and no bypass is needed.

## Credits

The world map of the Voyages tab (`static/world.svg`) and the country names
(`app/countries.py`) are made with [Natural Earth](https://www.naturalearthdata.com/)
(public domain), 1:50m admin-0 countries, built by
`scripts/build_world_map.py`. The app downloads nothing at run time.
