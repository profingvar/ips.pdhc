"""Flask application factory for eps.pdhc (formerly ips.pdhc, #1017)."""

import os
import logging

import click
from flask import Flask, redirect, url_for
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from app.config import config_by_name
from app.models.base import db


def create_app(config_name: str | None = None) -> Flask:
    """Create and configure the Flask application."""
    if config_name is None:
        config_name = os.environ.get("FLASK_ENV", "development")

    app = Flask(
        __name__,
        static_folder="../static",
        template_folder="templates",
    )
    app.config.from_object(config_by_name[config_name])

    # INV-04 (QC DEBT-44): fail closed on an unsafe configuration.
    from app.config import boot_guard_errors
    _boot_errors = boot_guard_errors(app.config)
    if _boot_errors:
        raise RuntimeError(
            "eps.pdhc refuses to start (INV-04): " + "; ".join(_boot_errors)
            + ". Set EPS_ENV=development only on a developer machine.")

    # Trust proxy headers from nginx (X-Forwarded-For, X-Forwarded-Proto, etc.)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    # Logging
    logging.basicConfig(
        level=logging.INFO,
        # #1017: every line carries the service's name, eps.pdhc.
        format="%(asctime)s [%(levelname)s] eps.pdhc %(name)s: %(message)s",
    )

    # Extensions
    db.init_app(app)
    CORS(app, origins=app.config.get("CORS_ORIGINS", []))

    # Always rollback before removing — prevents PendingRollbackError on next request
    @app.teardown_appcontext
    def shutdown_session(exception=None):
        db.session.rollback()
        db.session.remove()

    # Register blueprints
    from app.api.health import bp as health_bp
    from app.api.ips_routes import bp as ips_bp
    from app.api.push_routes import bp as push_bp
    from app.api.auth_routes import bp as auth_bp
    from app.api.audit_routes import bp as audit_bp
    from app.api.patient_extract_routes import bp as patient_extract_bp  # #1059
    from app.api.clinic_routes import bp as clinic_bp
    from app.api.patient_routes import bp as patient_bp
    from app.api.blocks_routes import bp as blocks_bp
    from app.api.admin_blocks_routes import bp as admin_blocks_bp
    from app.api.consents_routes import bp as consents_bp
    from app.api.care_access_routes import bp as care_access_bp  # D3 #406
    from app.api.patient_blocks_routes import bp as patient_blocks_bp
    from app.api.patient_consents_routes import bp as patient_consents_bp
    from app.api.patient_proxy_routes import bp as patient_proxy_bp
    from app.api.patient_self_routes import bp as patient_self_bp  # #1120
    from app.api.implant_routes import bp as implant_bp
    from app.api.copy_routes import bp as copy_bp
    from app.patient_portal import bp as patient_portal_bp
    from app.fhir.fhir_routes import bp as fhir_bp

    app.register_blueprint(health_bp)
    app.register_blueprint(ips_bp)
    app.register_blueprint(push_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(audit_bp)
    app.register_blueprint(patient_extract_bp)  # #1059
    app.register_blueprint(clinic_bp)
    app.register_blueprint(patient_bp)
    app.register_blueprint(blocks_bp)
    app.register_blueprint(admin_blocks_bp)
    app.register_blueprint(consents_bp)
    app.register_blueprint(care_access_bp)  # D3 #406
    app.register_blueprint(patient_blocks_bp)
    app.register_blueprint(patient_consents_bp)
    app.register_blueprint(patient_proxy_bp)
    app.register_blueprint(patient_self_bp)  # #1120
    app.register_blueprint(implant_bp)
    app.register_blueprint(copy_bp)
    app.register_blueprint(patient_portal_bp)
    app.register_blueprint(fhir_bp)
    # 2026-11-19: external read door (time-limited sso read grants).
    from app.api.external_read_routes import bp as external_read_bp
    app.register_blueprint(external_read_bp)

    # SSO login/callback/logout
    from app.api.sso_routes import bp as sso_bp
    app.register_blueprint(sso_bp)

    # Register admin UI blueprint. Import side-modules that attach
    # additional routes to the same blueprint BEFORE register; Flask
    # locks the blueprint at register time so late attachment fails
    # silently.
    from app.admin import bp as admin_bp
    from app import admin_block_lift as _admin_block_lift_module  # noqa: F401 — registers /admin/blocks/<g>/lift*
    app.register_blueprint(admin_bp)

    # #1017: count API requests per (Host, caller) so phase 4 of the
    # eps rename can prove ips.pdhc.se carries no traffic, per caller.
    from app.services.host_usage import record_request as _record_host_usage
    app.after_request(_record_host_usage)

    @app.cli.command("host-usage")
    @click.option("--host", "host_filter", default=None,
                  help="Only rows for this Host (e.g. ips.pdhc.se).")
    def _host_usage_cli(host_filter):  # noqa: D401
        """Read-only: API requests per (Host, caller), with last seen.

        A caller is an API key (guid + label), a read-grant partner, a
        bearer's SSO user_type, a refused credential's scheme, or an
        anonymous User-Agent product. Never a secret.
        """
        from app.services.host_usage import rows as _rows
        found = _rows(host_filter)
        click.echo("host\tcaller_kind\tcaller_id\tcaller_label\tcount\t"
                   "first_seen\tlast_seen")
        for r in found:
            click.echo("\t".join([
                r.host, r.caller_kind, r.caller_id, r.caller_label or "",
                str(r.count),
                r.first_seen.isoformat() if r.first_seen else "",
                r.last_seen.isoformat() if r.last_seen else ""]))
        click.echo(f"{len(found)} row(s), "
                   f"{sum(r.count for r in found)} request(s)")

    # Root URL → admin dashboard
    @app.route("/")
    def index():
        return redirect(url_for("admin.dashboard"))

    # Ticket #202 — `flask sweep-blocks` CLI.
    from app.services.block_expiry_service import sweep as _sweep_blocks

    @app.cli.command("sweep-blocks")
    def _sweep_blocks_cli():  # noqa: D401
        """Expire past-deadline blocks and re-impose timed-out
        indispensable_care lifts. Run hourly from cron."""
        import click as _click
        out = _sweep_blocks()
        _click.echo(
            f"sweep-blocks expired={out['expired']['expired']} "
            f"re_imposed={out['re_imposed']['re_imposed']}"
        )

    # #789 — `flask check-personnummer`, read-only.
    #
    # The decision on the pre-existing rows is FIX FORWARD: they are synthetic
    # and restamping would have to rewrite both PatientIndex.identifier_value
    # and the identifier inside each Patient resource_json, which is a
    # migration rather than an update. The same fill-forward choice #781 took
    # for patient_org_guid. This command is the other half of that decision --
    # leaving legacy rows is only defensible if their number is known and
    # visible rather than quietly assumed.

    @app.cli.command("check-personnummer")
    def _check_personnummer_cli():  # noqa: D401
        """Report how many patient identifiers are valid Swedish personnummer.

        Read-only. Counts by failure reason, and separates FOREIGN identifier
        systems (10 live patients carry US SSNs from the Synthea import) from
        BROKEN Swedish ones -- a foreign identifier is not a defect, and
        lumping the two together would overstate the problem.
        """
        import click as _click
        from collections import Counter
        from app.models.patient_index import PatientIndex
        from app.services import personnummer as pnr

        rows = db.session.query(PatientIndex).all()
        valid = 0
        foreign: Counter = Counter()
        reasons: Counter = Counter()
        no_identifier = 0
        for p in rows:
            if not p.identifier_value:
                no_identifier += 1
                continue
            if p.identifier_system != pnr.PERSONNUMMER_SYSTEM:
                foreign[p.identifier_system or "(no system)"] += 1
                continue
            why = pnr.describe_invalid(p.identifier_value, birth=p.birth_date)
            if why is None:
                valid += 1
            else:
                # Collapse to a class rather than the per-row message, so the
                # output is a summary and not 140 lines.
                if "check digit" in why:
                    reasons["invalid check digit"] += 1
                elif "not a personnummer" in why:
                    reasons["malformed (wrong length or shape)"] += 1
                elif "contradicts" in why or "says" in why:
                    reasons["disagrees with the patient's birth_date"] += 1
                elif "impossible date" in why:
                    reasons["impossible date"] += 1
                else:
                    reasons["other"] += 1

        _click.echo(f"patients: {len(rows)}")
        _click.echo(f"  valid Swedish personnummer : {valid}")
        _click.echo(f"  no identifier at all       : {no_identifier}")
        for sysname, n in foreign.most_common():
            _click.echo(f"  foreign identifier system  : {n}  ({sysname})")
        if reasons:
            _click.echo("  BROKEN Swedish personnummer:")
            for reason, n in reasons.most_common():
                _click.echo(f"      {n:>4}  {reason}")
        else:
            _click.echo("  BROKEN Swedish personnummer: 0")
        _click.echo("")
        kinds = Counter(pnr.classify(p.identifier_value) for p in rows
                        if p.identifier_value and p.identifier_system == pnr.PERSONNUMMER_SYSTEM)
        _click.echo("")
        _click.echo("Under the platform policy (synthetic only, #405/#990):")
        _click.echo(f"  synthetic (wrong check digit) : {kinds.get('synthetic', 0)}")
        _click.echo(f"  REAL-FORMAT (may be a person) : {kinds.get('real_format', 0)}")
        _click.echo(f"  malformed                     : {kinds.get('malformed', 0)}")
        _click.echo("Newly generated patients are built by "
                    "app.services.personnummer.build_synthetic (#990).")

    # #799 — `flask euips-report`, read-only.
    @app.cli.command("euips-report")
    def _euips_report_cli():  # noqa: D401
        """Report euIPS section coverage for every patient.

        Read-only. Says "all required sections present", never
        "EU-conformant" -- see euips_report for why that distinction is
        deliberate rather than cautious.
        """
        import click as _click
        from app.services import euips_report
        _click.echo(euips_report.format_report(euips_report.report()))

    @app.cli.command("migrate-r5-clinical-elements")
    @click.option("--apply", "do_apply", is_flag=True, default=False,
                  help="Write the changes. Omit for a dry run.")
    @click.option("--expect", type=int, default=None,
                  help="Abort unless exactly this many rows would change.")
    def _migrate_r5_clinical_elements_cli(do_apply, expect):  # noqa: D401
        """Bring stored MedicationStatement/Procedure rows to R5 (#934).

        DRY RUN BY DEFAULT; `--apply --expect <count from the dry run>` writes.
        Every change is a NEW VERSION through update_resource: the R4 content
        survives as `superseded`. TAKE A DUMP FIRST
        (`~/backups/predeploy/ips.pdhc/`).
        """
        from app.services import r5_clinical_migration as mig
        _run_versioned_migration(mig, do_apply, expect)

    @app.cli.command("sync-conditions-from-cdr")
    def _sync_conditions_from_cdr_cli():  # noqa: D401
        """#1070: derive every patient in the CDRs' Condition feeds (cron).

        The safety net behind icd11's immediate call. Idempotent; prints
        counts only (no patient identifiers). Unconfigured -> exit 2 by name.
        """
        from app.services import cdr_condition_sync as sync
        try:
            c = sync.sweep(trigger="cron")
        except sync.CdrSyncNotConfigured as exc:
            raise SystemExit(f"NOT CONFIGURED: {exc}") from None
        except sync.CdrSyncUnavailable as exc:
            raise SystemExit(f"CDR UNAVAILABLE: {exc}") from None
        click.echo("sync-conditions-from-cdr " + " ".join(f"{k}={v}" for k, v in c.items()))

    @app.cli.command("sync-patient-reported-from-cdr")
    def _sync_patient_reported_from_cdr_cli():  # noqa: D401
        """#1070: derive every patient's ENDORSED answers from the CDRs (cron).

        The safety net behind dashboard's immediate call. Idempotent; prints
        counts only. Unconfigured -> exit by name.
        """
        from app.services import cdr_condition_sync as sync
        try:
            c = sync.sweep_patient_reported(trigger="cron")
        except sync.CdrSyncNotConfigured as exc:
            raise SystemExit(f"NOT CONFIGURED: {exc}") from None
        except sync.CdrSyncUnavailable as exc:
            raise SystemExit(f"CDR UNAVAILABLE: {exc}") from None
        click.echo("sync-patient-reported-from-cdr " + " ".join(f"{k}={v}" for k, v in c.items()))
        # Operator 2026-12-02: alert information rides on this cron line (same
        # CDR, same key), so no crontab change is needed. Its own failure is
        # reported on its own line and never hides the line above.
        from app.services import cdr_alert_sync as alerts
        try:
            a = alerts.sweep(trigger="cron")
            click.echo("sync-alerts-from-cdr " + " ".join(f"{k}={v}" for k, v in a.items()))
        except (alerts.NotConfigured, alerts.Unavailable) as exc:
            click.echo(f"sync-alerts-from-cdr FAILED: {type(exc).__name__}: {exc}")

    @app.cli.command("sync-alerts-from-cdr")
    def _sync_alerts_from_cdr_cli():  # noqa: D401
        """Operator 2026-12-02: derive every patient's alert information
        (AllergyIntolerance, Flag, MedicationStatement, Immunization,
        Procedure, DeviceUsage) from the CDR. Idempotent; counts only."""
        from app.services import cdr_alert_sync as alerts
        try:
            a = alerts.sweep(trigger="cli")
        except alerts.NotConfigured as exc:
            raise SystemExit(f"NOT CONFIGURED: {exc}") from None
        except alerts.Unavailable as exc:
            raise SystemExit(f"CDR UNAVAILABLE: {exc}") from None
        click.echo("sync-alerts-from-cdr " + " ".join(f"{k}={v}" for k, v in a.items()))

    @app.cli.command("derive-conditions-from-cdr")
    @click.argument("path")
    @click.option("--apply", "do_apply", is_flag=True, default=False,
                  help="Write the changes. Omit for a dry run.")
    @click.option("--expect", type=int, default=None,
                  help="Abort unless exactly this many changes are planned.")
    def _derive_conditions_from_cdr_cli(path, do_apply, expect):  # noqa: D401
        """Make the EPS problems agree with the CDR, the record (#984).

        PATH is a JSON export of CDR Condition rows
        ({cdr, guid, patient_guid, raw_json}). DRY RUN BY DEFAULT; every
        change is a NEW VERSION or a new resource; nothing is deleted.
        """
        import json as _json
        import uuid as _uuid
        from collections import Counter
        from app.models.fhir_resource import FhirResource
        from app.services import cdr_condition_derivation as der
        from app.services.fhir_service import create_resource, update_resource
        with open(path) as fh:
            rows = _json.load(fh)
        current = {r.resource_id: r.resource_json for r in
                   db.session.query(FhirResource).filter_by(resource_type="Condition", status="active")}
        changes = der.plan(rows, current)
        n = Counter(a for a, *_ in changes)
        click.echo(f"{len(rows)} CDR Condition(s); planned {dict(n)}")
        if expect is not None and len(changes) != expect:
            raise SystemExit(f"ABORT: --expect {expect} but {len(changes)} planned. Nothing was written.")
        if not do_apply:
            click.echo(f"dry run -- nothing written. Re-run with --apply --expect {len(changes)}.")
            return
        for action, rid, pg, js in changes:
            if action in ("link", "update"):   # both are a NEW VERSION (#1070)
                if update_resource("Condition", rid, js) is None:
                    db.session.rollback()
                    raise SystemExit(f"ABORT: {rid} vanished. Rolled back.")
            else:
                create_resource("Condition", js, patient_guid=_uuid.UUID(pg))
        db.session.commit()
        after = [r.resource_json for r in db.session.query(FhirResource)
                 .filter_by(resource_type="Condition", status="active")]
        click.echo(f"wrote {len(changes)}; EPS Conditions now {len(after)}, "
                   f"CDR-backed {sum(der.is_cdr_backed(r) for r in after)}")

    @app.cli.command("derive-patient-reported-from-cdr")
    @click.argument("path")
    @click.option("--apply", "do_apply", is_flag=True, default=False,
                  help="Write the changes. Omit for a dry run.")
    @click.option("--expect", type=int, default=None,
                  help="Abort unless exactly this many changes are planned.")
    def _derive_patient_reported_cli(path, do_apply, expect):  # noqa: D401
        """Bring what the patient reported AND CARE ENDORSED into the EPS (#1044).

        PATH is a JSON export of CDR answer rows ({cdr, guid, patient_guid,
        link_id, value, data_origin, endorses_guid, reviewed_by_*,
        [card_section, card_version]}). Only an endorsement row (endorses_guid
        set, data_origin null) is a source; per patient and section only the
        LATEST endorsed card version (#1049), and an entry from an older
        version is retired (a new version with status `retired`).
        DRY RUN BY DEFAULT; every change is a new resource or a NEW VERSION;
        nothing is deleted, and an entry whose endorsement is not in PATH is
        reported as orphaned.
        """
        import json as _json
        import uuid as _uuid
        from collections import Counter
        from app.models.fhir_resource import FhirResource
        from app.models.patient_index import PatientIndex
        from app.services import cdr_patient_reported_derivation as der
        from app.services.fhir_service import (create_resource, retire_resource,
                                               update_resource)
        with open(path) as fh:
            rows = _json.load(fh)
        derived_q = (db.session.query(FhirResource)
                     .filter(FhirResource.resource_type.in_(der.DERIVED_TYPES)))
        current = {r.resource_id: r.resource_json for r in derived_q.filter_by(status="active")}
        retired = {rid for (rid,) in derived_q.filter_by(status=der.RETIRED)
                   .with_entities(FhirResource.resource_id)} - set(current)
        try:
            changes, report = der.plan(rows, current, retired)
        except ValueError as exc:
            raise SystemExit(f"ABORT: {exc}. Nothing was written.")
        known = {str(g) for (g,) in db.session.query(PatientIndex.guid)}
        missing = sorted({pg for _, _, _, pg, _ in changes} - known)
        if missing:
            raise SystemExit(f"ABORT: the EPS has no patient {missing}. Nothing was written.")
        n = Counter(a for a, *_ in changes)
        click.echo(f"{report['rows']} CDR row(s), {report['sources']} endorsement(s), "
                   f"{report['originals_ignored']} patient-generated original(s) ignored; "
                   f"planned {dict(n)}")
        for key in ("unattached", "orphaned", "unrecognised", "empty", "not_eps_form",
                    "no_information", "none_without_absent_code",
                    "replaced_by_newer_card"):
            if report[key]:
                click.echo(f"  {key}: {len(report[key])} -- {', '.join(report[key])}")
        if expect is not None and len(changes) != expect:
            raise SystemExit(f"ABORT: --expect {expect} but {len(changes)} planned. Nothing was written.")
        if not do_apply:
            click.echo(f"dry run -- nothing written. Re-run with --apply --expect {len(changes)}.")
            return
        for action, rtype, rid, pg, js in changes:
            if action in ("update", "retire"):
                done = (update_resource(rtype, rid, js) if action == "update"
                        else retire_resource(rtype, rid))
                if done is None:
                    db.session.rollback()
                    raise SystemExit(f"ABORT: {rid} vanished. Rolled back.")
            else:
                create_resource(rtype, js, patient_guid=_uuid.UUID(pg))
        db.session.commit()
        click.echo(f"wrote {len(changes)}")

    @app.cli.command("backfill-ucum-codes")
    @click.option("--apply", "do_apply", is_flag=True, default=False,
                  help="Write the changes. Omit for a dry run.")
    @click.option("--expect", type=int, default=None,
                  help="Abort unless exactly this many rows would change.")
    def _backfill_ucum_codes_cli(do_apply, expect):  # noqa: D401
        """Give UCUM-quantities without a code their UCUM code (#870).

        DRY RUN BY DEFAULT; every change is a NEW VERSION. A unit text with no
        mapping aborts the run before anything is written.
        """
        from app.services import ucum_code_backfill as mig
        _run_versioned_migration(mig, do_apply, expect)

    @app.cli.command("migrate-r5-device-elements")
    @click.option("--apply", "do_apply", is_flag=True, default=False,
                  help="Write the changes. Omit for a dry run.")
    @click.option("--expect", type=int, default=None,
                  help="Abort unless exactly this many rows would change.")
    def _migrate_r5_device_elements_cli(do_apply, expect):  # noqa: D401
        """Bring stored Device/DeviceUsage rows to the R5 element names (#908).

        DRY RUN BY DEFAULT. It prints what it would change and exits; only
        `--apply` writes. That is the right default for a command that edits
        stored clinical resources, and it makes `--expect` usable: run it
        dry, read the count, then run it with `--expect <that count>` so a
        table that changed underneath you aborts instead of being edited
        blind (#829 -- an in-place edit script that reports success having
        matched nothing).

        TAKE A DUMP FIRST. `~/backups/predeploy/ips.pdhc/`. This edits data,
        and #908 recommends leaving it alone entirely while the Device rows
        are synthetic -- run it before real implant data arrives (#905), not
        because it is urgent.

        What it does, and the one thing it refuses to do:
          - deletes `Device.patient` (R5 has no such element; the row's
            patient_guid is the linkage and is never touched here)
          - renames `Device.code` -> `type` and `DeviceUsage.subject` ->
            `patient`, which are RENAMES: that coding is a section's
            EXPLICITLY_ABSENT signal, and that reference is the patient.
          - where both names are present, keeps the R5 one. A stale
            `subject` never overwrites a valid `patient`.
        """
        import click as _click
        from app.models.fhir_resource import FhirResource
        from app.services import r5_device_migration as mig

        # #934: only CURRENT versions are migrated; a superseded row is history.
        rows = (db.session.query(FhirResource)
                .filter(FhirResource.resource_type.in_(mig.HANDLED_TYPES))
                .filter(FhirResource.status == "active")
                .all())
        summary = mig.plan(rows)
        _click.echo(f"examined {summary['examined']} row(s); "
                    f"{summary['affected']} would change")
        for change, n in sorted(summary["changes"].items()):
            _click.echo(f"  {change}: {n}")

        if expect is not None and summary["affected"] != expect:
            raise SystemExit(
                f"ABORT: --expect {expect} but {summary['affected']} rows "
                "would change. The table changed since the dry run, or the "
                "expectation was wrong. Nothing was written.")

        if not do_apply:
            _click.echo("dry run -- nothing written. Re-run with --apply "
                        f"--expect {summary['affected']} to write.")
            return

        # #934: each change is a NEW VERSION via update_resource; the pre-
        # migration content survives as `superseded`.
        from app.services.fhir_service import update_resource
        written = 0
        for r in rows:
            new_json, changes = mig.migrate_resource_json(
                r.resource_type, r.resource_json)
            if changes:
                update_resource(r.resource_type, r.resource_id, new_json)
                written += 1
        if written != summary["affected"]:
            db.session.rollback()
            raise SystemExit(
                f"ABORT: planned {summary['affected']} but wrote {written}. "
                "Rolled back.")
        db.session.commit()
        _click.echo(f"wrote {written} row(s).")

    @app.cli.command("rebuild-patient-state")
    @click.option("--patient", "patient_guid", default=None,
                  help="One patient guid. Omit to rebuild every patient.")
    def _rebuild_patient_state_cli(patient_guid):  # noqa: D401
        """Re-derive the bitemporal patient-state projection (#895).

        SAFE TO RUN AT ANY TIME. `patient_state_facts` is a projection: every
        row comes from `fhir_resources` or `patient_clinic_assignments`, and
        this command deletes and re-derives rather than patching. If the
        projection is ever wrong, the answer is to run this -- nothing
        originates there, so nothing can be lost by rebuilding it.

        Nothing calls it automatically yet, which means the projection is
        EMPTY until it is run. That is the open half of #895 and is tracked
        separately: a projection nothing rebuilds is the same shape as a
        column nothing populates (#900).
        """
        import click as _click
        from app.models.patient_index import PatientIndex
        from app.services import patient_state
        guids = ([patient_guid] if patient_guid else
                 [str(g) for (g,) in db.session.query(PatientIndex.guid).all()])
        total = 0
        for g in guids:
            total += patient_state.rebuild_for_patient(g)
        db.session.commit()
        _click.echo(f"rebuilt {len(guids)} patient(s), {total} fact rows")

    @app.cli.command("euips-report-batch")
    @click.argument("batch_guid")
    def _euips_report_batch_cli(batch_guid):  # noqa: D401
        """Report euIPS section coverage for ONE generation batch (#797)."""
        import click as _click
        from app.services import euips_report
        r = euips_report.report(batch_guid)
        if r["patients"] == 0:
            _click.echo(f"No patients in batch {batch_guid}.")
            return
        _click.echo(euips_report.format_report(r))

    @app.cli.command("generate-patients")
    @click.option("--clinic", "clinic_guid", required=True,
                  help="ips clinic GUID to assign the patients to.")
    @click.option("--count", default=4, show_default=True, type=int)
    @click.option("--skip-clinical", is_flag=True, default=False,
                  help="Patient + assignment + document header only; no "
                       "clinical sections. For when sim.pdhc will own the "
                       "observations.")
    def _generate_patients_cli(clinic_guid, count, skip_clinical):  # noqa: D401
        """Generate a synthetic patient cohort for one clinic.

        The same code the admin button runs — it was extracted so a browser
        session is no longer the only way in.

        REFUSES a clinic it cannot resolve. Generating patients with no
        assignment would create exactly the 28-patient problem this work
        exists to end: a patient with no organisation is invisible to every
        organisation-scoped reader, collected and then unreadable by whoever
        collected them.
        """
        import click as _click
        from app.models.clinic import Clinic
        from app.models.base import db as _db
        from app.services import mock_generator

        clinic = _db.session.query(Clinic).filter_by(guid=clinic_guid).first()
        if clinic is None:
            raise SystemExit(
                "no clinic %s — refusing to generate unassigned patients"
                % clinic_guid)
        if not clinic.organisation_guid:
            raise SystemExit(
                "clinic %r has no organisation_guid, so its patients could "
                "not be org-scoped — refusing" % clinic.name)

        r = mock_generator.generate(clinic_guid, count=count,
                                    skip_clinical=skip_clinical)
        _click.echo(
            "generated %d patients for %s\n"
            "  careunit   : %s\n"
            "  caregiver  : %s%s\n"
            "  batch      : %s   (purgeable as a unit)\n"
            "  euIPS      : %d/%d carry all three required sections\n"
            "  resources  : %d"
            % (r["created"], r["clinic_name"], r["organisation_guid"],
               r["care_organisation_guid"] or "(none recorded)",
               "  <- same as careunit" if r["care_organisation_guid"] ==
               r["organisation_guid"] else "",
               r["batch_guid"], r["conformant"], r["created"],
               r["resources"]))

    @app.cli.command("sync-care-hierarchy")
    @click.option("--token", envvar="SSO_SYNC_TOKEN", default=None,
                  help="An sso Bearer token. sso's require_auth accepts ONLY "
                       "`Authorization: Bearer`.")
    @click.option("--dry-run/--no-dry-run", default=True,
                  help="Default DRY RUN.")
    def _sync_care_hierarchy_cli(token, dry_run):  # noqa: D401
        """Mirror sso's vårdgivare/vårdenhet hierarchy onto clinics.

        Fills `clinics.care_organisation_guid` so ips can answer BOTH care
        levels without every consumer calling sso. Where sso records no
        parent, the caregiver is set EQUAL to the care unit — the operator's
        "if careunit is not given, careunit := caregiver" — stored rather than
        recomputed by each reader.

        An organisation sso does not know is reported and left alone. Guessing
        a parent would assert a legal relationship, and a vårdenhet is the
        spärrgräns.
        """
        import click as _click
        from app.services import care_hierarchy_sync as sync_mod
        try:
            _click.echo(sync_mod.format_report(
                sync_mod.sync(token, dry_run=dry_run)))
        except sync_mod.SsoHierarchyUnavailable as e:
            raise SystemExit("sync aborted, nothing written: %s" % e)

    @app.cli.command("euips-header-backfill")
    @click.option("--limit", type=int, default=None,
                  help="Only the oldest N patients.")
    @click.option("--dry-run/--no-dry-run", default=True,
                  help="Default DRY RUN. --no-dry-run WRITES patient data.")
    @click.option("--seed", type=int, default=None,
                  help="Reproducible names/numbers, so a dry run and the real "
                       "run produce the same values.")
    def _euips_header_backfill_cli(limit, dry_run, seed):  # noqa: D401
        """Give patients that predate #792 a document header.

        Dry run by DEFAULT. A contact person and an insurance policy are
        statements about a real person, and these rows feed cdr_6, analyse and
        every spärr decision downstream — manufactured ones would be
        indistinguishable later from data a clinician entered. So the operator
        chooses, and nothing runs on deploy.

        Idempotent: a patient that already has a RelatedPerson or Coverage is
        skipped for that resource rather than given a second one.
        """
        import click as _click
        from app.services import euips_header_backfill as bf
        _click.echo(bf.format_plan(
            bf.run(limit=limit, dry_run=dry_run, seed=seed)))

    # Create tables and bootstrap — guarded for concurrent gunicorn workers
    with app.app_context():
        try:
            db.create_all()
        except Exception:
            logging.getLogger(__name__).info(
                "db.create_all() handled by another worker — skipping"
            )

        from app.services.bootstrap_service import bootstrap_superuser
        bootstrap_superuser(
            app.config.get("BOOTSTRAP_SU_USERNAME", ""),
            app.config.get("BOOTSTRAP_SU_PASSWORD", ""),
        )

    return app


def _run_versioned_migration(mig, do_apply, expect):
    """Shared body of the stored-resource migrations (#934, #870).

    `mig` supplies HANDLED_TYPES, migrate_resource_json and plan. Active rows
    only; every change is a NEW VERSION through update_resource; the write
    count must equal the plan or the transaction is rolled back.
    """
    import click as _click
    from app.models.fhir_resource import FhirResource
    from app.services.fhir_service import update_resource

    rows = (db.session.query(FhirResource)
            .filter(FhirResource.resource_type.in_(mig.HANDLED_TYPES))
            .filter(FhirResource.status == "active")
            .all())
    summary = mig.plan(rows)
    _click.echo(f"examined {summary['examined']} row(s); "
                f"{summary['affected']} would change")
    for change, n in sorted(summary["changes"].items()):
        _click.echo(f"  {change}: {n}")
    left = mig.unmapped(rows) if hasattr(mig, "unmapped") else {}
    if left:
        raise SystemExit(f"ABORT: no mapping for unit text(s) {left}. Nothing was written.")
    if expect is not None and summary["affected"] != expect:
        raise SystemExit(
            f"ABORT: --expect {expect} but {summary['affected']} rows "
            "would change. Nothing was written.")
    if not do_apply:
        _click.echo("dry run -- nothing written. Re-run with --apply "
                    f"--expect {summary['affected']} to write.")
        return
    written = 0
    for r in rows:
        new_json, changes = mig.migrate_resource_json(r.resource_type, r.resource_json)
        if changes:
            update_resource(r.resource_type, r.resource_id, new_json)
            written += 1
    if written != summary["affected"]:
        db.session.rollback()
        raise SystemExit(
            f"ABORT: planned {summary['affected']} but wrote {written}. "
            "Rolled back.")
    db.session.commit()
    _click.echo(f"wrote {written} new version(s).")
