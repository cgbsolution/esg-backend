"""The migrations themselves, oldest first. Never edit a step that has shipped."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from .. import models as M
from .. import models_platform as P
from .. import models_connectors as C
from .. import models_intake as I
from .. import models_quality as Q
from .. import models_analytics as AN
from .. import models_apparel as AP
from .. import models_board as BD
from .. import models_scope3 as S3
from .. import models_social as SO
from .. import models_supplier as SP
from . import add_columns, create_tables, step

# Audit rows can be added and read, nothing else. A statement-level trigger is
# needed for TRUNCATE, which row triggers never see.
AUDIT_GUARD = """
CREATE OR REPLACE FUNCTION esg_audit_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'The audit log is append-only: % is not allowed.', TG_OP USING ERRCODE = 'insufficient_privilege';
END $$;
DROP TRIGGER IF EXISTS esg_audit_no_change ON "EsgAuditLog";
CREATE TRIGGER esg_audit_no_change BEFORE UPDATE OR DELETE ON "EsgAuditLog" FOR EACH ROW EXECUTE FUNCTION esg_audit_is_append_only();
DROP TRIGGER IF EXISTS esg_audit_no_truncate ON "EsgAuditLog";
CREATE TRIGGER esg_audit_no_truncate BEFORE TRUNCATE ON "EsgAuditLog" FOR EACH STATEMENT EXECUTE FUNCTION esg_audit_is_append_only();
"""

# Workflow stamps on a ledger row may change. What it says was measured may not,
# or an issued run could no longer be reproduced.
LEDGER_GUARD = """
CREATE OR REPLACE FUNCTION esg_record_value_is_fixed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW."partition", NEW."plantId", NEW."periodMonth", NEW."metricCode", NEW."value", NEW."unit", NEW."normalisedValue", NEW."normalisedUnit")
     IS DISTINCT FROM
     (OLD."partition", OLD."plantId", OLD."periodMonth", OLD."metricCode", OLD."value", OLD."unit", OLD."normalisedValue", OLD."normalisedUnit") THEN
    RAISE EXCEPTION 'An activity record cannot be changed. Add a superseding record.' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS esg_record_value_fixed ON "EsgActivityRecord";
CREATE TRIGGER esg_record_value_fixed BEFORE UPDATE ON "EsgActivityRecord" FOR EACH ROW EXECUTE FUNCTION esg_record_value_is_fixed();
"""


async def script(conn: AsyncConnection, sql: str) -> None:
    """Run several statements. Function bodies are split on their $$ quotes, not on every semicolon."""
    stmts, buf, quoted = [], "", False
    for line in sql.strip().splitlines():
        buf += line + "\n"
        if line.count("$$") % 2:
            quoted = not quoted
        if not quoted and line.rstrip().endswith(";"):
            stmts.append(buf)
            buf = ""
    for s in stmts:
        await conn.exec_driver_sql(s)


@step("0001_foundation")
async def foundation(conn: AsyncConnection) -> None:
    await create_tables(conn, P.PLATFORM_TABLES)
    await add_columns(conn, M.EsgAuditLog, ["actorRole", "beforeJson", "afterJson", "reason"])
    await add_columns(conn, M.EsgActivityRecord, ["origin", "ingestedById", "ingestedAt", "extractionConfidence", "rawPayloadHash"])
    await add_columns(conn, M.EsgCalculationRun, ["title", "reason", "engineVersion"])
    await conn.execute(text("""
        UPDATE "EsgActivityRecord" SET
          origin = CASE WHEN "sourceType" = 'MODULE' THEN 'safeops360' WHEN "sourceType" = 'IMPORT' THEN 'legacy_import'
                        WHEN "sourceType" = 'API' THEN 'connector' WHEN "aiAssisted" THEN 'ocr' ELSE 'manual' END,
          "ingestedById" = "makerId", "ingestedAt" = "createdAt"
        WHERE "ingestedAt" IS NULL"""))
    await script(conn, AUDIT_GUARD)
    await script(conn, LEDGER_GUARD)


@step("0002_tenant_config")
async def tenant_config(conn: AsyncConnection) -> None:
    await add_columns(conn, M.EsgTenantSetting, ["shortName", "logoUrl", "fyStartMonth", "displayJson", "xbrlEntryPoint"])
    # Runs get a name a person would use. The old free-text note named the seed or the restatement's id.
    await conn.execute(text("""
        UPDATE "EsgCalculationRun" r SET title = coalesce(
            (SELECT max(p.fy) FROM "EsgReportingPeriod" p WHERE p.partition = r.partition AND p.status IN ('LOCKED', 'RESTATED')
               AND p.fy IN (SELECT q.fy FROM "EsgReportingPeriod" q WHERE q.partition = r.partition GROUP BY q.fy HAVING count(*) = 12)),
            'All years') || ' initial calculation', note = NULL
        WHERE r.title IS NULL AND r.kind = 'FINAL' AND r.note ILIKE '%demo seed%'"""))
    await conn.execute(text("""
        UPDATE "EsgCalculationRun" r SET
          title = 'Restatement: ' || trim(to_char(x."periodMonth", 'Month')) || ' ' || to_char(x."periodMonth", 'YYYY') || ' '
                  || lower(left(m.name, 1)) || substr(m.name, 2) || ' correction at ' || pl.code,
          reason = x.reason, note = NULL
        FROM "EsgRestatement" x JOIN "EsgMetricDefinition" m ON m.code = x."metricCode" JOIN "Plant" pl ON pl.id = x."plantId"
        WHERE r.title IS NULL AND x."afterRunId" = r.id"""))
    await conn.execute(text("""UPDATE "EsgCalculationRun" SET title = CASE kind WHEN 'RESTATEMENT' THEN 'Restatement' ELSE 'Calculation' END
                               WHERE title IS NULL"""))


@step("0003_tamil")
async def tamil(conn: AsyncConnection) -> None:
    """Tamil joins Hindi and Kannada for contributor screens."""
    from ..catalog import METRICS

    await add_columns(conn, M.EsgMetricDefinition, ["nameTa"])
    for m in METRICS:
        if m.get("nameTa"):
            await conn.execute(text('UPDATE "EsgMetricDefinition" SET "nameTa" = :n WHERE code = :c AND "nameTa" IS NULL'),
                               {"n": m["nameTa"], "c": m["code"]})


@step("0004_quality")
async def quality(conn: AsyncConnection) -> None:
    """Anomaly thresholds and findings; why a blocked value was approved anyway."""
    await create_tables(conn, Q.QUALITY_TABLES)
    await add_columns(conn, M.EsgActivityRecord, ["approvalReasonCode", "approvalJustification"])


@step("0005_intake")
async def intake(conn: AsyncConnection) -> None:
    """Bills read into drafts: the documents, what was read against what was kept, and each site's meters."""
    await create_tables(conn, I.INTAKE_TABLES)


@step("0006_connectors")
async def connectors(conn: AsyncConnection) -> None:
    """ERP, HRMS and meter connectors: mapping templates and their versions, connectors, runs and every source row."""
    await create_tables(conn, C.CONNECTOR_TABLES)


@step("0007_scope3")
async def scope3(conn: AsyncConnection) -> None:
    """Factor library, Scope 3 relevance, mapping table, import batches and lines, and per-run line results.
    The company chooses its GWP set. A factor change now waits for a restatement run; changes flagged
    before this step were applied by the run their publication made, so they count as resolved."""
    await create_tables(conn, S3.SCOPE3_TABLES)
    await add_columns(conn, M.EsgTenantSetting, ["gwpSet"])
    await add_columns(conn, M.EsgDisclosureFlag, ["resolvedAt", "resolvedRunId"])
    await conn.execute(text('UPDATE "EsgDisclosureFlag" SET "resolvedAt" = "createdAt" WHERE "resolvedAt" IS NULL'))


@step("0101_supplier_portal")
async def supplier_portal(conn: AsyncConnection) -> None:
    """Supplier contacts and sign-in, versioned questionnaires and translations, campaigns,
    findings on supplier answers. Answers already given keep their meaning: a number in the
    question's unit, accepted only when the questionnaire was reviewed."""
    await create_tables(conn, SP.SUPPLIER_TABLES)
    await add_columns(conn, M.SupplierQuestionnaire, SP.QUESTIONNAIRE_COLUMNS)
    await add_columns(conn, M.SupplierResponse, SP.RESPONSE_COLUMNS)
    await add_columns(conn, P.EsgOutboxEmail, SP.OUTBOX_COLUMNS)
    await conn.execute(text("""UPDATE "SupplierQuestionnaire" SET "submittedAt" = "respondedAt", "submitCount" = 1
                               WHERE "respondedAt" IS NOT NULL AND "submittedAt" IS NULL"""))
    await conn.execute(text("""UPDATE "SupplierResponse" r SET "reviewStatus" = CASE q.status WHEN 'REVIEWED' THEN 'ACCEPTED' ELSE 'PENDING' END,
                                      "enteredValue" = r."numericValue", "updatedAt" = r."answeredAt"
                               FROM "SupplierQuestionnaire" q WHERE q.id = r."questionnaireId" AND r."reviewStatus" IS NULL"""))


@step("0008_social")
async def social(conn: AsyncConnection) -> None:
    """BRSR social and governance forms, the policy register and the SafeOps360 feed. An entry keeps
    what its source said about it (the incidents behind a SafeOps360 figure); a restatement a feed
    raises keeps the new figure's provenance and may name no approver (any restatement approver decides)."""
    await create_tables(conn, SO.SOCIAL_TABLES)
    await add_columns(conn, M.EsgActivityRecord, SO.RECORD_COLUMNS)
    await add_columns(conn, M.EsgRestatement, SO.RESTATEMENT_COLUMNS)
    await conn.execute(text('ALTER TABLE "EsgRestatement" ALTER COLUMN "approverId" DROP NOT NULL'))
    await conn.execute(text('CREATE INDEX IF NOT EXISTS "ix_EsgRestatement_groupKey" ON "EsgRestatement" ("groupKey")'))


@step("0102_analytics")
async def analytics(conn: AsyncConnection) -> None:
    """Abatement projects for the cost curve, saved scenarios with their hashes, cited benchmarks,
    and the Copilot's turns. The discount rate and carbon price already live in EsgParameter."""
    await create_tables(conn, AN.ANALYTICS_TABLES)


@step("0103_board")
async def board(conn: AsyncConnection) -> None:
    """The board paper: reworded headlines kept with the facts they were checked against, and the
    board packs exported, each with its file hash and the runs its figures came from."""
    await create_tables(conn, BD.BOARD_TABLES)


@step("0104_apparel")
async def apparel(conn: AsyncConnection) -> None:
    """Higg FEM imports (facility map, assessments waiting for review), the ZDHC conformance list,
    supplier chemical inventories and wastewater tests, and the wastewater limits they are judged
    against. A partner's supplier-specific Scope 3 figure says where it came from and whether it was
    verified; a site chemical line keeps its ZDHC list match."""
    await create_tables(conn, AP.APPAREL_TABLES)
    await add_columns(conn, M.EsgSiteChemical, AP.SITE_CHEMICAL_COLUMNS)
    await add_columns(conn, M.ValueChainPartner, AP.PARTNER_COLUMNS)
    await conn.execute(text('''UPDATE "ValueChainPartner" SET "scope3Source" = 'supplier_portal'
                               WHERE "scope3EmissionsTco2e" IS NOT NULL AND "scope3Source" IS NULL'''))


@step("0105_xbrl_label")
async def xbrl_label(conn: AsyncConnection) -> None:
    """The taxonomy label stored on the last XBRL export no longer says "demo"."""
    from ..xbrl import DEMO_TAXONOMY_VERSION, LEGACY_TAXONOMY_VERSION
    await conn.execute(text('UPDATE "EsgTenantSetting" SET "xbrlTaxonomyVersion" = :new WHERE "xbrlTaxonomyVersion" = :old'),
                       {"new": DEMO_TAXONOMY_VERSION, "old": LEGACY_TAXONOMY_VERSION})


@step("0106_capa_ref_per_company")
async def capa_ref_per_company(conn: AsyncConnection) -> None:
    """CAPA numbers are per company (ESG-CAPA-0001 in each); they were unique across companies, so a
    second company's first chemistry screening failed."""
    await conn.execute(text('ALTER TABLE "EsgIssueCapa" DROP CONSTRAINT IF EXISTS "EsgIssueCapa_refNo_key"'))
    await conn.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS "uq_EsgIssueCapa_partition_refNo" ON "EsgIssueCapa" (partition, "refNo")'))


@step("0107_demo_tenant")
async def demo_tenant(conn: AsyncConnection) -> None:
    """A company can be marked as a demonstration company. Demo mode (persona switching without a
    password) works only for such a company and only on a server started with DEMO_MODE=true.
    No company is marked here: a seed or `python -m scripts.demo_prepare` does it, on a local copy."""
    await add_columns(conn, M.EsgTenantSetting, ["isDemo"])


@step("0111_assessor_access")
async def assessor_access(conn: AsyncConnection) -> None:
    """Whether an external assessor may download evidence files or only open them in the browser.
    Off for every company until its admin turns it on; both are logged."""
    await add_columns(conn, M.EsgTenantSetting, ["assessorDownloads"])


@step("0112_core_breakdowns")
async def core_breakdowns(conn: AsyncConnection) -> None:
    """BRSR Core breakdowns and the fixes of the December 2026 hard test: where each site discharges water and
    how it is treated; why a factor set was published; when the BRSR was last exported as XBRL (it shared a
    column with the taxonomy version)."""
    await add_columns(conn, M.EsgSiteProfile, ["dischargeTo", "dischargeTreatment"])
    await add_columns(conn, M.EmissionFactorSet, ["approvalReason"])
    await add_columns(conn, M.EsgTenantSetting, ["xbrlLastExportAt"])
    # the waste streams and routes the BRSR Core waste table needs
    from uuid import uuid4

    from ..catalog import METRIC_BY_CODE

    for code in ("WASTE_PLASTIC_T", "WASTE_BIOMEDICAL_T", "WASTE_CND_T", "WASTE_BATTERY_T", "WASTE_REUSED_T", "WASTE_OTHER_DISPOSAL_T"):
        m = METRIC_BY_CODE[code]
        await conn.execute(text(
            'INSERT INTO "EsgMetricDefinition" (id, code, name, "nameHi", "nameKn", "nameTa", unit, dimension, category, aggregation, '
            '"dataType", frequency, "siteScope", "ownerFunction", "evidenceRequired", "allowNegative", "sortOrder", "createdAt", "updatedAt") '
            "VALUES (:id, :code, :name, :hi, :kn, :ta, :unit, :dim, :cat, 'SUM', 'NUMBER', :freq, :scope, :owner, :ev, false, :so, now(), now()) "
            "ON CONFLICT (code) DO NOTHING"),
            {"id": uuid4().hex, "code": code, "name": m["name"], "hi": m["nameHi"], "kn": m["nameKn"], "ta": m["nameTa"], "unit": m["unit"],
             "dim": m["dimension"], "cat": m["category"], "freq": m["frequency"], "scope": m["siteScope"], "owner": m["ownerFunction"],
             "ev": m["evidenceRequired"], "so": m["sortOrder"]})


@step("0109_policy_matrix")
async def section_b_answers(conn: AsyncConnection) -> None:
    """BRSR Section B questions 5 to 9 and 12, kept for each financial year beside the policy register:
    commitments, performance and the reasons a principle has no policy (per principle), the director's
    statement, the highest authority and the sustainability committee (for the company)."""
    await create_tables(conn, SO.POLICY_ANSWER_TABLES)


@step("0110_apparel_checks")
async def apparel_checks(conn: AsyncConnection) -> None:
    """Restricted substances are matched by substance group and tested concentration: a site inventory
    line keeps its lab result and the CAS number that matched. Site wastewater results are judged
    against two-sided limits (the single limit becomes the ceiling; pH also gets its ZDHC floor) and
    say who recorded them. A chemistry or wastewater source raises one CAPA at most."""
    from ..apparel.zdhc import LIMITS

    await add_columns(conn, M.EsgSiteChemical, ["testedConcentration", "testedUnit", "testReportRef", "testedOn", "matchedCas"])
    await add_columns(conn, M.EsgWastewaterTest, ["limitMin", "limitMax", "recordedAt", "recordedById", "reportRef"])
    await conn.execute(text('UPDATE "EsgWastewaterTest" SET "limitMax" = "limitValue" WHERE "limitMax" IS NULL AND "limitMin" IS NULL'))
    ph_min = next(lo for par, unit, lo, _hi, _c in LIMITS if par == "pH")
    await conn.execute(text('''UPDATE "EsgWastewaterTest" SET "limitMin" = :lo WHERE parameter = 'pH' AND unit = 'pH' AND "limitMin" IS NULL'''),
                       {"lo": ph_min})
    await conn.execute(text('''UPDATE "EsgWastewaterTest" SET passed = NOT ((value > "limitMax" AND "limitMax" IS NOT NULL)
                                                                   OR (value < "limitMin" AND "limitMin" IS NOT NULL))'''))
    await conn.execute(text('''CREATE UNIQUE INDEX IF NOT EXISTS "uq_EsgIssueCapa_source" ON "EsgIssueCapa" (partition, "sourceKind", "sourceId")
                               WHERE "sourceKind" IN ('CHEMISTRY', 'WASTEWATER')'''))
