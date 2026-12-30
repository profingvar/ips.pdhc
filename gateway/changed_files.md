/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/euips_header.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/ips_generator.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/admin.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/api/patient_routes.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_euips_header.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_euips_header_custodian.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/euips_header_backfill.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/__init__.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/docs/technical.md
/Users/martiningvar/T7_sidewinder/ips.pdhc/docs/user_manual.md
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/fhir_service.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/models/clinic.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/care_hierarchy_sync.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/__init__.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/migrations/add_clinic_care_organisation.sql
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_one_guid_and_care_levels.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/mock_generator.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/admin.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/__init__.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/guids.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/api/clinic_routes.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/api/patient_routes.py
/Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_clinic_guid_guard.py

## 2026-10-09 — #811 admin patient list: sort, archive, batch inspect
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/models/patient_index.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/admin.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/templates/patients.html
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/migrations/add_patient_archived_at.sql  (NEW, APPLIED to prod)
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_admin_patient_archive_sort.py  (NEW)
- 2026-10-09 gateway/app/services/mock_generator.py — age range (#812): resolve_age_range, AgeRangeError, _birth_date_for_age
- 2026-10-09 gateway/app/admin.py — generate-mock takes age_min/age_max, refuses a bad range, redirects to the patient list
- 2026-10-09 gateway/app/templates/patients.html — Age from / Age to fields
- 2026-10-09 gateway/tests/test_mock_generator_age_range.py (NEW)
- 2026-10-09 gateway/app/api/patient_routes.py — POST /api/v1/patients/validate-identifier (#813)
- 2026-10-09 gateway/tests/test_validate_identifier_endpoint.py (NEW)
- 2026-10-09 gateway/app/api/clinic_routes.py — POST /api/v1/clinics/<guid>/generate-cohort (#815)
- 2026-10-09 gateway/tests/test_generate_cohort_endpoint.py (NEW)

## 2026-11-12 — #990: synthetic personnummer carry a WRONG check digit again (#405)
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/personnummer.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/mock_generator.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/admin.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/api/clinic_routes.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/api/patient_routes.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/__init__.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_personnummer_synthetic_990.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_mock_generator_789_790.py

## 2026-12-02 — who ended an entry (operator: "Visa även vem som avslutade en post på kortet")
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/cdr_alert_write.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/admin.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/cdr_condition_derivation.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/euips_summary.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/services/patientkort_view.py
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/templates/_patientkort.html
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/static/css/patientkort.css
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/app/templates/summary_edit.html
- /Users/martiningvar/T7_sidewinder/ips.pdhc/gateway/tests/test_ended_by_card.py (NEW, 15 tests)

- 2026-12-03 gateway/app/admin.py, gateway/app/templates/patient_detail.html, gateway/tests/test_edit_name_su.py — SU-only name edit

- 2026-12-03 gateway/app/admin.py, gateway/app/templates/patient_detail.html, gateway/tests/test_edit_name_su.py — SU identity edit: personnummer, födelsedatum, kön

- 2026-12-03 gateway/app/templates/_patientkort.html, static/css/patientkort.css, app/admin.py, patient_detail.html — card link "Ändra personuppgifter" (SU), return flow

- 2026-12-03 app/models/identity_correction_request.py, migrations/add_identity_correction_requests.sql, app/api/patient_identity_corrections_routes.py, app/services/auth_service.py, app/services/patient_extract.py, app/admin.py, app/__init__.py, app/models/__init__.py, templates (patient_detail, base, dashboard, identity_corrections), tests/test_identity_corrections.py, tests/test_patient_extract_1059.py — patient asks for identity correction, SU handles

- 2026-12-03 gateway/app/admin.py (_open_corrections), app/api/patient_routes.py, app/templates/_patientkort.html, tests/test_patientkort_api.py — open correction requests on the card, SU only

- 2026-12-03 gateway/app/api/patient_identity_corrections_routes.py (reader_is_su, GET /api/v1/identity-corrections/open), app/__init__.py, app/api/patient_routes.py, tests/test_patientkort_api.py — SU list of patients with open correction requests

- 2026-12-03 gateway/app/api/patient_identity_corrections_routes.py (patient routes REMOVED), app/__init__.py, tests/test_identity_corrections.py — eps takes no correction requests from patients (operator)

- 2026-12-03 REMOVED (operator: "Ta bort de tomma SU-delarna också"): correction-request SU parts — revert of 4d2638c 871fed7 6329ec0 9b79d83 ab63bc3: app/__init__.py, app/admin.py, app/api/patient_identity_corrections_routes.py (deleted), app/api/patient_routes.py, app/models/__init__.py, app/models/identity_correction_request.py (deleted), app/services/auth_service.py, app/services/patient_extract.py, templates (_patientkort, base, dashboard, patient_detail, identity_corrections deleted), migrations/add_identity_correction_requests.sql (deleted; the prod table is left, 0 rows), tests

- 2026-12-03 PROD DB: DROP TABLE identity_correction_requests in ips_db (0 rows, no FK; guarded in one transaction). Dump first: ~/backups/predeploy/eps/predrop_icr_20261203T202833Z.pgdump on miserver

- 2026-12-30 T-0005 (PDHC-MDR-02 §5 ruff S): gateway/app/services/care_hierarchy_sync.py, gateway/deploy/smoke_siblings.py — refuse non-http(s) URLs before urlopen (S310); gateway/wsgi.py — dev server binds APP_HOST, default 127.0.0.1 (S104); tests/test_care_hierarchy_sso_url.py — file: base url refused. DEBT-03 PIN audit: no change needed (all literals synthetic)
