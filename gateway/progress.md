## QC Batch #3 — hardening (DEBT-41..44) (2026-12-29)

Branch `fix/qc-batch3-ips-hardening`, NOT DEPLOYED (review by Gemini Neon).
Merges the live, unmerged `anhorig-dashboard-eps-1104` (#1104, #1105, #1110,
#1120, `patient_self_routes.py`) so git matches what runs.

* DEBT-41 — `/api/v1/auth/keys*`: create/list SU only; revoke/rotate SU or the
  key's owner; an ApiKey caller cannot manage keys; scopes must be in
  `patient_read_scope.KNOWN_EPS_SCOPES` (400 otherwise; `[]` still allowed).
* DEBT-42 — `app/services/patient_read_scope.py`. Professional SSO callers are
  scoped to patients with an ACTIVE assignment at their clinics (#899 rule) on
  `/fhir/Patient/<id>`, `$ips`, `/fhir/<type>[/<id>]`, `GET /fhir/Patient`,
  `POST /api/v1/patients/search`, `/api/v1/ips/cards*`, `/snapshots*`.
  Service keys: unscoped (legacy) keys unchanged; keys with `fhir:read`/
  `fhir:write` admitted; keys holding ONLY narrow scopes (blocks:read,
  consents:emit, implants:write, external:summary, patients:*) get 403; keys
  with an unknown scope keep legacy access. Not yet scoped: `PUT /fhir/Patient`,
  `POST /fhir/<type>` (writes).
* DEBT-44 — INV-04 boot guard (`config.boot_guard_errors`): refuses
  AUTH_DISABLED, placeholder SECRET_KEY, default/placeholder DATABASE_URL unless
  TESTING or `EPS_ENV=development`. `.dockerignore` (root + gateway), SSO state
  values no longer logged, LAN IP removed from deploy docs.
* UI: base font 15px, `:focus-visible` ring, confirm() on Archive (purge and
  move-clinic already had one).


## #792 — euIPS document header (2026-10-08)

Phase B2. `app/services/euips_header.py` + `euips_header_backfill.py`,
`GET /api/v1/patients/<guid>/euips-header`, wired into `ips_generator` and the
mock generator. DEPLOYED.

### The watch item drove the design

#792 flags that the Composition custodian, the Patient's
`managingOrganization` and the `PatientClinicAssignment` row are three places
holding ONE organisation — the #768 shape, where three organisation
identifiers on one datapoint failed to collapse and a Rule 24 gate scoped on
the wrong org.

**THE ASSIGNMENT IS AUTHORITATIVE.** `_custodian_clinic` reads it from
`PatientClinicAssignment` — what cross-service consumers actually query, since
`/api/v1/clinics/<guid>/patients` joins on that table and not on
`managingOrganization` — and custodian, author and attester are projections of
it. A stale `managingOrganization` does not win, and is not swallowed either:
`custodian_disagreement` surfaces it as a bundle `meta.tag` and as
`custodian_mismatch` in the endpoint. #768 happened because a mismatch was
invisible; preferring the right source silently is only half a fix.

No assignment ⇒ no custodian, author or attester. An unattributed document is
correct; an invented attribution is not.

### Decisions a reviewer should push back on if they disagree

- **All three parties are the Organization, not a Practitioner.** A generated
  summary has no human author; naming one would put a clinician who does not
  exist into clinical data, where no later reader could tell the fabrication
  from a real attribution. FHIR permits Organization for `author` and
  `attester.party`.
- **A guardian only for a minor.** An adult may have a *god man*, but that is
  a court appointment, not an inference from age. Unknown age ⇒ no guardian,
  because unknown is not minor. Measured over 3000 draws of the generator's
  1940–2010 birth range: **101 minors, 101 guardians** — the path fires, and
  only there.
- **`Coverage.insurer` is a display-only Reference.** ips holds no region
  registry, so `Organization/<guid>` would point at nothing — the dangling
  reference #771 and #768 are both about. PUBLICPOL regional cover, insurer
  derived from the patient's city so a Stockholm resident is not on Region
  Skåne's books.
- **Country of origin has no FHIR Composition element.** Rather than mint an
  extension URL no validator would recognise, it rides on the custodian
  Organization's and the Patient's `address.country`, and the module says so
  instead of implying a standard exists.

### Unverified and labelled

`CODES_VERIFIED = False`, like `euips_sections`, and the endpoint returns it.
Two R5-vs-R4 shapes are asserted and want a reviewer's eye, because the R4 form
would validate nowhere: `Coverage` uses `kind` + `insurer` (R4: `payor`, no
`kind`), and `Composition.attester.mode` is a CodeableConcept (R4: plain code).
Both have explicit tests.

Header resources are fetched separately from the clinical types so they never
reach `_build_sections` — a "Coverage section" is a section the guideline does
not define.

### Live verification (ips-app-1, real patient 8f83e561…)

```
route registered : ['/api/v1/patients/<guid>/euips-header']
unauthenticated  : 401 Missing Authorization header
assigned clinic  : Test Clinic  org 7f003d04-…
custodian        : urn:uuid:7f003d04-…  display 'Test Clinic'
attester mode    : CodeableConcept, code 'legal'
language         : sv-SE      mismatch: None
guardian         : not_applicable — "patient is an adult, so a guardian
                   would be invented"   (age 68)
RelatedPerson: 0   Coverage: 0
header complete  : False   missing: ['contact_person', 'health_insurance']
```

### The header is half derived, half stored — so the deploy only half fixed it

That last line is the finding. Deriving on read gave **every existing patient**
a correct custodian, author, attester and language the moment the image
restarted. The two STORED resources were absent for all of them, because
nothing had written them.

`flask euips-header-backfill` closes the gap. **DRY RUN BY DEFAULT**, and
deliberately not a migration: it writes statements about real people (a next of
kin, an insurance policy) and these rows feed cdr_6, analyse and every spärr
decision downstream, so manufactured ones would be indistinguishable later from
data a clinician entered. Idempotent; `--seed` makes the dry run and the real
run produce identical values.

Production dry run, 2026-10-08 — **nothing written, awaiting operator go/no-go**:

```
patients examined       : 150
need contact persons    : 150
need health insurance   : 150
need a document language: 150
of which legal guardians: 5   (minors only)
```

618 passed; `tests/test_patient_portal_html.py`'s draft-banner test fails
identically with these changes stashed (pre-existing, unrelated).

### #792 backfill APPLIED — 2026-10-08, operator-authorised

Pre-write snapshot: `miserver:~/backups/predeploy/ips.pdhc/792/ips_20261008T091737Z.pgdump`
(188K, `pg_dump -Fc` of `ips_db`). Taken because the backfill patches 150
existing `Patient.resource_json` rows in place, not only inserts.

Run with `--seed 20261008`, so the dry run and the applied run produced
identical values and the operation is reproducible:

```
patients examined       : 150
created RelatedPerson   : 155     (150 contacts + 5 guardians)
created Coverage        : 150
patched language        : 150
patched Patient.contact : 150
```

Verified afterwards:

| check | result |
|---|---|
| `fhir_resources` Coverage / RelatedPerson | 150 / 155 |
| patients with no contact person | **0** |
| patients with no insurance | **0** |
| guardians created, and their ages | 5 — **[3, 3, 9, 16, 17]** |
| any guardian on an adult or unknown age | **none** |
| language spread | sv-SE 133, en-GB 8, so-SO 4, fi-FI 2, ar 2, fa 1 |
| headers still incomplete | **0** |
| second `--no-dry-run` run | created 0, patched 0 — idempotent |

**The guardian ages are worth noting.** The mock generator only produces
1940–2010 births, so its youngest patient is 16. Ages **3 and 9** are
Synthea-imported patients — the guardian rule is therefore doing real work on
imported data, not just on generated cohorts, and the age gate is what keeps it
from attaching a guardian to the 145 adults.

Endpoint re-check on the same real patient that reported
`missing: ['contact_person','health_insurance']` before the backfill:

```
RelatedPerson    : 1   Coverage: 1
header complete  : True   missing: []
guardian         : not_applicable — "patient is an adult, so a guardian
                   would be invented"   (age 68)
custodian        : urn:uuid:7f003d04-…  'Test Clinic'     mismatch: None
```

So #792 is now complete for the existing population as well as for newly
generated patients.

## 2026-10-08/09 — the operator principle: one guid, personnummer, caregiver + careunit

Operator, 2026-10-08:

> Patient information must be reachable by THE guid wherever it is in the
> platform, and a guid must have a 1:1 relation to a personnummer, a caregiver
> and a careunit. If careunit is not given then the careunit should be set to
> the caregiver.

### Conformance before the work — every patient failed, twice

| rule | before |
|---|---|
| one guid, reachable everywhere | **0 / 150** — every patient carried two |
| 1:1 guid ↔ personnummer | **0 / 150 valid** — all doubled-century |
| 1:1 guid ↔ caregiver + careunit | 122 had one org, **28 had none** |

The personnummer finding is why a wipe became the only honest route: #789's fix
applied to newly generated patients and **none had been generated since**, so
the entire population carried a malformed identifier. A personnummer is an
identity, not a field — recomputing one changes who the record is about.

### What was changed

**Rule 1.** `fhir_service` minted two independent uuid4s for one person:
`PatientIndex.guid` took the column default while `resource_id` came from the
FHIR resource. `PatientIndex.guid` is now set EQUAL to the resource id. The
platform guid stays canonical (#782, the CDRs and §1 of the technical manual
all call it that); a FHIR resource id is free-form by spec, so that is the side
with room to give. A non-UUID resource id cannot be unified — that patient
keeps two ids and the breach is logged, never silently tolerated.

**Rules 2b/3.** `clinics.care_organisation_guid` added (migration
`add_clinic_care_organisation.sql`). ips could not express the two levels at
all before: an assignment recorded ONE unlabelled organisation and the
hierarchy lived only in sso, so every consumer had to call sso to learn which
level it was looking at — and a vårdenhet is the **spärrgräns**, so that is a
legal distinction. `Clinic.to_dict()` now returns `care_unit_guid`,
`care_organisation_guid` and `is_own_caregiver`.

**The operator's fallback is STORED, not recomputed.** Where sso records no
parent, `care_organisation_guid = organisation_guid`. A rule every consumer
re-derives is a rule some consumer gets wrong. NULL is also safe:
`is_own_caregiver()` treats an unsynced row as its own caregiver, the same
fallback, so an unsynced clinic degrades to the correct answer.

`flask sync-care-hierarchy` mirrors sso (dry-run default) and refuses to invent
a caregiver for an organisation sso does not know — #767 and #780 were exactly
that. Applied 2026-10-08 to **11 of 11 clinics, zero unresolved**; only UAS has
a real parent (Region Uppsala), every other organisation is its own caregiver.

**The generator is no longer browser-only.** `generate_mock_data` was ~200
lines inside a route reading `request.form` and reporting via `flash()`, so an
SSO browser session was the only way to run it. Extracted to
`app/services/mock_generator.py`; the route still calls it, and
`flask generate-patients` is the second caller. The CLI REFUSES a clinic it
cannot resolve — unassigned patients are the 28-patient problem this work ends.

### Conformance after — new cohort clean, legacy unchanged

Same measurement script, run again:

```
NEW cohort — UAS, batch 1cea906c   (n=60)
  one guid                 60/60
  valid personnummer       60/60   (invalid 0, duplicated 0)
  both care levels         60/60   (no organisation 0)
  euIPS required sections  60/60

LEGACY cohort                      (n=150)
  one guid                  0/150
  valid personnummer        0/150
  both care levels        122/150   (28 have no organisation)
  euIPS required sections  40/150
```

### Why UAS, and why the legacy 150 stayed

Operator chose **option A**: regenerate alongside rather than wipe.

UAS already existed, held zero patients, and is the platform's ONLY real
vårdenhet with a caregiver above it — so it gives a second populated
organisation *and* the only careunit ≠ caregiver case, making the two-level
display verifiable instead of degenerate. No sso write was needed.

The legacy 150 stayed because **22 of them are referenced by 27
ServiceRequests anchoring all 690 data-exchange grants**, including
CambioCaregiver's 680 and Medituner's 6. `data_exchange_grants
.service_request_guid` is a FK with `NO ACTION`, so Postgres would have refused
the delete. I had recommended deleting those SRs as "records that shouldn't
exist"; that was wrong, and the recommendation was withdrawn before anything
was deleted.

### Org scoping is finally verifiable — and verified

It could not be tested before: every patient sat in one organisation, so a
correct filter and a broken one returned the same rows (the #779 failure mode).
With two populated organisations, through the DEPLOYED request.pdhc code:

```
Test Clinic  org=7f003d04 -> clinic=2cc4e9e1 -> 122 patients
UAS          org=7d55624c -> clinic=02b83b6b ->  60 patients
overlap: 0
UAS-only caller resolving Test Clinic's org: REFUSED
```

Note the org guid and the clinic guid are different values in both rows — that
mapping is the #779 boundary, and it is exercised here rather than asserted.

### Outstanding

- The legacy 150 remain non-conformant by design. They are reachable, they
  serve the two partner integrations, and their state is recorded above rather
  than hidden.
- `test_optional_sections_795`'s advance-directive assertion is flaky:
  directives generate at 0.15 and are skipped for minors, so P(zero in 40) is
  about 0.2%. Observed once, then three clean full runs.

---

## 2026-10-09 — #811 admin patient list: sortable headers, archive, batch inspect

Operator: "Sort it upon click on the header row, default creation date. Add an
archive button beside the view button. Do not delete, retain searchability etc
but do not list it."

### Sorting is SERVER-SIDE, and that is not an implementation detail

The list is capped at 100 rows (`LIST_LIMIT`, unchanged). A client-side sort
would reorder the 100 rows that happened to be fetched and present the result
as "the patients sorted by X" — wrong the moment a 101st patient exists, and
there are 216 in production. So the sort is in the query, driven by header
links, with `PATIENT_SORTS` as an **allowlist**: `getattr(PatientIndex, key)`
on a query-string value would reach any attribute on the model.

Default is now `created` descending, was `family_name`. A cohort that was just
generated was previously buried mid-alphabet.

`Organisation`, `Cards` and `Resources` deliberately get **no** sort header:
all three are computed per row after the query, so there is nothing to ORDER
BY, and a header that silently sorted one page would be worse than no header.

### Archive is a NEW column, not the `is_active` that already exists

`patient_index.is_active` looks made for this. It is not available: it is FHIR
`Patient.active` and it is already filtered by `app/api/clinic_routes.py` on
`GET /api/v1/clinics/<guid>/patients` — the roster **sim.pdhc builds cohorts
from**. Reusing it would have made "archive" silently also mean "remove from
every org-scoped roster and stop receiving generated data".

So `archived_at TIMESTAMPTZ NULL` (migration `add_patient_archived_at.sql`,
applied to prod, idempotent, partial index on the selective direction). A
timestamp rather than a bool answers "archived?" and "when?" in one column.

What archiving does **not** do: it does not delete, does not touch
`is_active`, does not remove the clinic assignment, and does not change a
single API response. An archived patient is still returned by
`GET /api/v1/patients/<guid>` and still appears in its clinic's roster. The
only thing that changes is the default admin list. Searching by name or
identifier still finds them, marked `archived`; `?archived=1` shows them alone.
Archive is a POST (a GET that writes gets followed by prefetch) and carries the
current q/sort/dir/archived/batch so the operator lands back where they were.

### Batch inspection

"are those patients in the list or how can I inspect them?" — they are in the
list, mixed in and indistinguishable. Each batch row now has **Inspect**,
which filters the list by `generation_batch_guid`. A malformed guid returns
nothing rather than falling through to the unfiltered list under a heading
claiming to show one batch.

The batches card now also spells out, in words, that **Purge is a permanent
delete and is not Archive**, including that observations already pushed to
cdr_6 are not removed and will point at patients that no longer exist.

### A real defect this found, in my own first version

`log_event` does `add` + `flush` and leaves the commit to the caller — as all
32 call sites in this service do. I committed the patient change first and
logged after, so the audit row was flushed into a transaction nobody committed
and discarded when the request ended. **The archive landed in production and
the audit entry did not**, while the SQLite suite stayed green: the fixture's
session keeps a flushed row visible to the next query, so the assertion passed
against a row that would never exist.

Fixed to one commit covering both (which also makes the change and its audit
record atomic). The test now calls `_db.session.rollback()` before counting, so
only a genuinely committed row survives — verified by reintroducing the bug.

### Verified

- 678 tests pass (18 new). Each new test verified load-bearing: reverting the
  default sort, the archive filter, the batch filter or the commit order turns
  the relevant ones red.
- Migration applied to prod: `archived_at timestamptz NULL` +
  `ix_patient_index_archived`; re-run is a clean no-op. 216 patients, 0 archived.
- Deployed (`docker-compose up -d --build`; host == in-image hash; no
  dependency drift, 32 packages; `/api/v1/health` 200).
- Live render against the real 216-row table: default 100 rows, 5 sort headers,
  Archive on every row, 3 batch Inspect links, archived view empty, malformed
  batch returns 0 rows, bogus sort key falls back to 200.
- Live archive → unarchive round-trip on Postgres: `archived_at` set then
  cleared, `is_active` untouched, hidden from default view, present in archived
  view, still findable by search, both audit rows committed. State restored.

---

## 2026-10-09 — #812: the generator takes an AGE RANGE

Operator: "Set the age range in the IPS generator." Previously hardcoded
`random.randint(1940, 2010)` birth years, so every cohort spanned the same 70
years and a plandef aimed at (say) a 40-75 population could not be given a
matching patient set.

**Ages, not birth years.** An operator thinks "40 to 75"; converting by hand is
annoying and drifts a year every January. The form takes `age_min`/`age_max`,
blank means the default span of 16-86 — which is what 1940-2010 amounted to in
2026 — so an unchanged run behaves exactly as before.

A bad range is **refused, not clamped**: `resolve_age_range` raises
`AgeRangeError` on an inverted range or one outside 0-120, the route flashes it
and creates nobody. A cohort generated for the wrong ages looks exactly like one
generated for the right ages — there is no later symptom — so it has to fail at
the point of asking.

### The off-by-one, which I wrote and the test caught

Sampling a birth *year* makes everyone whose birthday has not happened yet this
year one year younger than asked for — most of a cohort, for most of the year.
`_birth_date_for_age` computes from the age instead.

My first version still had it: it compared the full candidate date against
today, and `date(1976, 12, 1) > date(2026, 10, 9)` is false for every plausible
birth date because the year dominates, so the correction never fired. Requesting
a single age made it unmissable — `{49, 50}` where only `{50}` is correct. The
fix compares `(month, day)` only, and `test_a_single_age_holds_for_EVERY_day_of_
the_year` probes 1 January, 30 June and 31 December so a test run in October
cannot hide a seasonal error.

The generate route now also redirects to **the patient list** rather than the
dashboard, so the batch just created can be Inspected immediately, and the
confirmation states the age span used.

### Verified live

```
  default span:      (16, 86)
  ages 40-75    ->   min=40 max=75  (n=40)
  single age 50 ->   distinct ages: [50]
  inverted range:    refused — "minimum age 75 is above maximum age 40"
  form fields:       Age from / Age to present
```

696 tests pass (18 new).

---

## 2026-10-09 — #813: ips answers "is this personnummer valid?"

`POST /api/v1/patients/validate-identifier`, under `require_auth`, batch, one
result per input in order. Body `{"identifiers": [{"value", "birth_date"} | str]}`,
returns `{"results": [{"value", "valid", "problem", "normalised"}]}`. `problem`
is `describe_invalid`'s message, which names the expected digit — "invalid
personnummer" alone sends an operator looking at the wrong thing.

### Why it exists

ips owns the rule (`app/services/personnummer.py`, #789) and had no endpoint
for it. So request.pdhc grew a SECOND Luhn implementation. Two implementations
of one rule is the shape that cost #784 and #786 a day each.

### A correction worth recording, because the mistake is instructive

That second implementation was deleted earlier today on a **false premise**. It
was dropped because it flagged `19610115-9638`, which I stated ips's own
generator had produced and considered valid. Both halves were wrong:

* `19610115-9638` is a **hand-written fixture** in `tests/test_euips_header.py`.
* ips's own validator **rejects** it — `build("1961-01-15")` yields
  a valid number (the test form is `19121212-1212`). The generator is clean: 30/30 valid in a fresh pool.

So the local check had been **right**, and deleting it left request.pdhc silent
about broken identifiers. `test_the_two_hand_written_fixtures_are_INVALID` pins
those two values precisely so the belief cannot become plausible again.

The lesson is not "trust the local check" — it is "ask the service that owns the
rule", which is what this endpoint is for.

### POST, with the value in the body, deliberately

A personnummer is personal data. In a URL path it reaches this app's access log,
nginx's, any proxy between, and a `Referer` header — all places it is hard to
find and harder to erase. The value is never logged here either.
`test_the_value_is_not_in_the_URL` asserts there is no GET form.

### Also covered

A **valid** number that contradicts the record's `birth_date` is invalid, with
the reason naming both dates — the #789 self-contradiction, which neither a
length check nor a checksum alone catches. A malformed entry does not fail the
batch. Order and length of `results` are asserted, because the caller zips them
against its own list.

709 tests pass (13 new). Deployed; verified over the real wire from
`request_pdhc_app`.

---

## 2026-10-09 — #815: generate a cohort over HTTP

`POST /api/v1/clinics/<guid>/generate-cohort`, ApiKey-authed, returning the
generator's report including the **batch_guid**.

The generator had two callers — the SU-SSO admin form and a Flask CLI command —
so no tool outside a browser could create a cohort. "Pick a clinic, make 10
patients aged 40-75, then generate their data" is one operator task, and
splitting it across two UIs is how the batch GUID gets lost between them.

**This opens no new capability.** `POST /api/v1/clinics/<guid>/patients` already
lets an API-key holder create patients, and sim's Synthea importer does exactly
that in bulk. This is the same power with the names, personnummer and euIPS
sections filled in.

Refusals, all tested: a bad age range is **400 and creates nobody** (refused,
not clamped — a cohort generated for the wrong ages looks exactly like one
generated for the right ages); a clinic with no `organisation_guid` is **409**,
because its patients could not be org-scoped and would be invisible to every
reader; an unknown clinic 404, a malformed guid 400, a bad count 400.

`skip_clinical` defaults to **true** here, unlike the admin form: a caller
reaching this endpoint is a generator pipeline, and the next step is normally
sim supplying the observations. Two sources of clinical truth for one patient is
what the flag exists to prevent.

Audited as `patient_cohort_generate`. The audit test rolls back before counting,
so only a committed row passes — and it caught the missing `db.session.commit()`
after `log_event` on the first run, which is the same trap recorded this morning
for #811.

721 tests pass (12 new). Deployed; in-image hash verified, /api/v1/health 200.

## #934 — append-only for real (2026-11-16)
Operator decision: backfills and migrations create a NEW VERSION; nothing
mutates resource_json in place. Measured first: table 6 MB, 4231 rows all v1, 0
superseded; a version costs nothing. Both in-place writers now go through
update_resource; an AST guard fails any `x.resource_json = ...` outside
fhir_service. Reader traps fixed: implant_routes._existing (unordered .first()).
Verified: the batch purge already removes every version (Patient rows carry
patient_guid), patient_index follows the new version.
New CLI `flask migrate-r5-clinical-elements` (dry run default, --apply --expect):
322 MedicationStatement + 18 Procedure to R5 as v2, R4 content kept as v1.
pytest: 1300 passed.
APPLIED in production 2026-11-16: pg_dump first (~/backups/predeploy/ips.pdhc/ips_db_pre934apply_*.dump, 1.0 MB), then `--apply --expect 340` -> 340 new versions. Table 4231 -> 4571 rows (340 superseded), 0 resource_ids with >1 active row, re-dry 0. euIPS section status for all 302 patients IDENTICAL before/after (hash 694aca6c3c2d; medications 54 absent / 132 present / 116 missing unchanged). IPS bundle generated for a migrated patient: medication section populated, R5 shape. Smoke 10/10.

## #870 — 50 UCUM quantities without a code (2026-11-16)
The 2026-06-03 seed stored 50 Observation valueQuantities with system UCUM
and only a unit text; two texts (mmHg, mL/min/1.73m2) are not UCUM. New CLI
`flask backfill-ucum-codes` maps them (mm[Hg], mL/min/{1.73_m2}) as new
versions; an unmapped text aborts the whole run. Today's generators already
write valid codes. pytest: 1311 passed.
APPLIED in production 2026-11-16: pg_dump first (~/backups/predeploy/ips.pdhc/ips_db_pre870apply_*.dump), `--apply --expect 50` -> 50 new versions (4621 rows, 390 superseded). Re-dry 0, sections hash unchanged (694aca6c3c2d), 0 codeless UCUM quantities, all 12 distinct codes valid per termbank $lookup. Smoke 10/10.

## #984/#985 (2026-11-16): operator decision — the CDR is the record for diagnoses (and observations); icd11 codes into the CDR; the ips EPS is a summary derived from the CDR (`derive-conditions-from-cdr`); the dashboard chips read the EPS. EPS Conditions were backfilled into their home CDR (`import-eps-conditions`); those with no home CDR stay, marked not CDR-backed.

## 2026-12-02 — who ended an entry, on the card (operator: "Visa även vem som avslutade en post på kortet"), local, NOT deployed
- `cdr_alert_write.ended(rtype, cur, when, *, by)`: the version that ends one of
  the six summary types carries the complex extension `urn:pdhc:fhir:extension:ended-by`
  (`who` valueReference Practitioner/<guid> + name, `when` valueDateTime). The
  original author is left alone. `by` is required: an end with no identity is a
  ValueError, so nothing is written (the edit page flashes "Inget sparades").
- `euips_summary.entry()` exposes `ended_by` {name, reference, at}, read by
  `cdr_condition_derivation.ended_by()`. The Condition derivation (`new_eps_condition`
  and `refreshed`) copies the CDR row's ended-by extension, and removes it when the
  CDR no longer has one (a reopened diagnosis). `set_by` needed no change: it already
  picks the participant author first, and icd11 now sends one.
- Card: an ended entry shows "· avslutad av <namn>" (or "felregistrerad av"), and an
  inactive diagnosis chip shows "avslutad av <namn>". The name only: the date and the
  guid are in the pop-out (an "Avslutad" row under Tillkomst). Edit page: "Avslutad av X, datum".
- pytest: 1678 passed, 1 skipped (baseline 1663 + 15 new). Revert controls: ended()
  reverted 11 fail; derivation carry disabled 2 fail; card view+template reverted 2 fail;
  edit template reverted 1 fails.
- New sha256: _patientkort.html 4a09f93f9479…, patientkort.css 88672f9b9094…,
  patientkort_view.py 655d443f5551… (dashboard/record pin copies; re-copy).
