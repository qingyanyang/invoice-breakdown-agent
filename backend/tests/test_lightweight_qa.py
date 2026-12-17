"""Lightweight in-process QA: internal review only, never certified delivery."""

from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app import main
from app.checkpoints import setup_checkpoints
from app.config import Settings, settings
from app.execution_tables import execution_runs
from app.features.allocation.calculate import AllocationPolicy, allocate
from app.features.classification import model as classification_model
from app.features.extraction.reader import extract_workbook
from app.features.extraction.references import Reference
from app.features.qa.checks import (
    FULL_ONLY_CHECKS, LIGHTWEIGHT_CHECKS, LIGHTWEIGHT_QA_VERSION, QA_VERSION, inspect_lightweight,
)
from app.features.qa.engine import EngineUnavailable, LightweightQAEngine, QAEngine
from app.features.qa.packages import S, QABook, remove_review_banner
from app.features.qa.records import approved_for_delivery, current_status, retryable, run_status
from app.features.qa.use_cases import engine_fingerprint
from app.features.reconciliation.calculate import reconcile
from app.features.workbooks.generate import generate_workbook
from app.features.workbooks.layout import SUMMARY
from test_allocation_api import TRADE_BY_ROW, fixture_model
from test_classification_api import START, configured_skill  # noqa: F401
from test_reconciliation import SOURCE
from test_reconciliation_api import ALICE, FIXTURES, service, success
from test_slack_dm import FakeSlack, drain, event, interaction, rows, signed, slack_demo  # noqa: F401
from test_workbook_qa import start_delivery
from app.channels.slack.tables import files as slack_file_receipts, threads
from app.features.qa import release
from app.features.qa.packages import REVIEW_TEXT
from app.outcomes import FailureKind, UseCaseError

SOURCE_BYTES = (FIXTURES / "reconciliation.xlsx").read_bytes()


def evidence(target=None):
    extraction = extract_workbook(SOURCE_BYTES)
    recon = reconcile(extraction, SOURCE, {})
    assignments = []
    for item in recon["selected_rows"]:
        key = Reference.from_dict(item["reference"]).key
        trade = TRADE_BY_ROW.get(key, "Other")
        assignments.append({
            "row": key, "trade": trade, "area": "Level 1", "amount": item["contribution"],
            "scope_origin": "in_source", "protected_by_default": trade in {"Make Good", "Access Panel"},
        })
    classification = {
        "assignments": assignments, "gst_basis": recon["gst_basis"],
        "working_scope_total": recon["working_scope_total"],
        "classified_total_exact": str(sum((Decimal(item["amount"]) for item in assignments), Decimal(0))),
    }
    basis = "excluding_gst" if target is not None else None
    report = allocate(recon, classification, target, basis, AllocationPolicy())
    assert report["status"] == "ready_for_workbook"
    generated = generate_workbook(SOURCE_BYTES, extraction, recon, report)
    inputs = {
        "extraction": extraction, "reconciliation": recon, "allocation": report, "classification": classification,
        "target": target, "gst_basis": basis, "scope": SOURCE, "scope_answers": {},
        "policy": AllocationPolicy().model_dump(),
    }
    mapping = {item["original"]: item["copied"] for item in generated.report["source_sheets"]}
    return generated.data, inputs, mapping


def record_for(result):
    return {"qa_version": LIGHTWEIGHT_QA_VERSION, "status": current_status(result.checks), "checks": result.checks,
            "candidate": result.candidate, "preview": result.preview, "owner_review": None}


def with_parts(data, changes=None, extra=None):
    output = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(output, "w", compression=ZIP_DEFLATED) as updated:
        for name in original.namelist():
            updated.writestr(name, (changes or {}).get(name, original.read(name)))
        for name, payload in (extra or {}).items():
            updated.writestr(name, payload)
    return output.getvalue()


def statuses(result, names):
    return {name: result.checks[name]["status"] for name in names}


@pytest.mark.parametrize("target", [None, Decimal("282.54")])
def test_lightweight_passes_deterministic_checks_and_never_claims_engine_checks(target):
    review, inputs, mapping = evidence(target)
    result = inspect_lightweight(SOURCE_BYTES, review, inputs, mapping)

    assert statuses(result, LIGHTWEIGHT_CHECKS) == dict.fromkeys(LIGHTWEIGHT_CHECKS, "passed")
    assert statuses(result, FULL_ONLY_CHECKS) == dict.fromkeys(FULL_ONLY_CHECKS, "not_performed")
    assert "not recalculate" in result.checks["recalculation"]["detail"]
    assert "not render" in result.checks["preview_coverage"]["detail"]
    finance = result.checks["financial_reconciliation"]
    assert finance["evidence"]["formula_results"] == "stored_values_not_recalculated"
    assert "not recalculated" in finance["detail"]
    assert result.candidate is None and result.preview is None

    record = record_for(result)
    assert run_status(record) == "ready_for_internal_review"
    assert record["status"] == current_status(result.checks) == "blocked"
    assert not approved_for_delivery(record) and not retryable(record)
    assert inspect_lightweight(SOURCE_BYTES, review, inputs, mapping) == result


@pytest.mark.parametrize("mutate", [
    lambda data: b"not a workbook",
    lambda data: data[: len(data) // 2],
    lambda data: with_parts(data, extra={"xl/vbaProject.bin": b"macro"}),
    lambda data: with_parts(data, changes={"xl/_rels/workbook.xml.rels": ZipFile(BytesIO(data)).read(
        "xl/_rels/workbook.xml.rels").replace(b"</Relationships>", (
            b'<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            b'externalLink" Target="https://example.invalid/book.xlsx" TargetMode="External"/></Relationships>'))}),
], ids=["not_zip", "truncated", "macro", "external_link"])
def test_lightweight_rejects_corrupt_and_unsafe_packages(mutate):
    review, inputs, mapping = evidence()
    result = inspect_lightweight(SOURCE_BYTES, mutate(review), inputs, mapping)

    assert result.checks["package_safety"]["status"] == "failed"
    assert result.checks["artifact_integrity"]["status"] == "passed"
    assert run_status(record_for(result)) == "blocked"
    assert not retryable(record_for(result))


def edited(review, sheet_name, edit):
    book = QABook(review)
    sheet = book.sheets[sheet_name]
    edit(sheet)
    return book.dump([sheet])


def test_lightweight_detects_changed_source_sheet():
    review, inputs, mapping = evidence()
    copied = next(iter(mapping.values()))

    def change_literal(sheet):
        ref, node = next((ref, node) for ref, node in sheet.nodes.items()
                         if node.find(S + "f") is None and node.find(S + "v") is not None
                         and sheet.cells[ref]["cell_type"] == "n")
        node.find(S + "v").text = "987654.32"

    result = inspect_lightweight(SOURCE_BYTES, edited(review, copied, change_literal), inputs, mapping)
    assert result.checks["source_preservation"]["status"] == "failed"
    assert run_status(record_for(result)) == "blocked"


def test_lightweight_detects_changed_report_amount():
    review, inputs, mapping = evidence(Decimal("282.54"))

    def change_total(sheet):
        node = next(iter(sheet.formulas().values()))
        node.find(S + "v").text = "1.00"

    result = inspect_lightweight(SOURCE_BYTES, edited(review, SUMMARY, change_total), inputs, mapping)
    finance = result.checks["financial_reconciliation"]
    assert finance["status"] == "failed" and finance["locations"][0]["sheet"] == SUMMARY
    assert result.checks["source_preservation"]["status"] == "passed"
    assert run_status(record_for(result)) == "blocked"


def test_lightweight_requires_the_awaiting_qa_label():
    review, inputs, mapping = evidence()
    result = inspect_lightweight(SOURCE_BYTES, edited(review, SUMMARY, remove_review_banner), inputs, mapping)
    assert result.checks["workbook_structure"]["status"] == "failed"
    assert run_status(record_for(result)) == "blocked"


def test_lightweight_detects_incomplete_classification_coverage():
    review, inputs, mapping = evidence()
    classification = dict(inputs["classification"])
    classification["assignments"] = classification["assignments"][1:]
    result = inspect_lightweight(SOURCE_BYTES, review, {**inputs, "classification": classification}, mapping)
    assert result.checks["classification_coverage"]["status"] == "failed"
    assert run_status(record_for(result)) == "blocked"


def test_lightweight_record_with_unperformed_required_check_is_retryable():
    review, inputs, mapping = evidence()
    checks = dict(inspect_lightweight(SOURCE_BYTES, review, inputs, mapping).checks)
    checks["artifact_integrity"] = {**checks["artifact_integrity"], "status": "not_performed"}
    record = {"qa_version": LIGHTWEIGHT_QA_VERSION, "status": current_status(checks), "checks": checks}
    assert run_status(record) == "blocked" and retryable(record)


def test_lightweight_engine_runs_no_spreadsheet_engine():
    with pytest.raises(EngineUnavailable):
        LightweightQAEngine().run("calculate", b"data")


def test_execution_fingerprint_includes_qa_mode_version_and_engine(monkeypatch):
    lightweight = engine_fingerprint(LightweightQAEngine())
    full = engine_fingerprint(QAEngine("docker", "invoice-breakdown-qa:local"))
    assert lightweight[:2] == ["lightweight", LIGHTWEIGHT_QA_VERSION]
    assert full == ["full", QA_VERSION, "invoice-breakdown-qa:local", "docker"]
    assert engine_fingerprint(QAEngine("podman", "invoice-breakdown-qa:local")) != full

    class DuckEngine:
        def run(self, operation, data):
            raise AssertionError

    monkeypatch.setattr(settings, "qa_worker_image", "configured:image")
    assert engine_fingerprint(DuckEngine()) == ["full", QA_VERSION, "configured:image", settings.qa_docker_runtime]


def test_qa_mode_is_explicit_and_defaults_to_full():
    assert Settings(_env_file=None).qa_mode == "full"
    assert Settings(_env_file=None, qa_mode="lightweight").qa_mode == "lightweight"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, qa_mode="certified")


@pytest.mark.anyio
async def test_lightweight_api_reports_internal_review_and_keeps_the_delivery_gate_closed(
    task_runtime, configured_skill, monkeypatch,  # noqa: F811
):
    monkeypatch.setattr(classification_model, "propose", fixture_model)
    await setup_checkpoints(settings)
    async with service() as client:
        main.app.state.qa_engine = LightweightQAEngine()
        task, artifact = await start_delivery(client, SOURCE_BYTES)
        qa_path = task + "/delivery/qa"
        payload = {**START, "expected_artifact_id": artifact["artifact_id"]}
        qa = success(await client.post(qa_path, headers=ALICE, json=payload))
        assert qa["status"] == "ready_for_internal_review"
        assert qa["qa_mode"] == "lightweight" and qa["qa_version"] == LIGHTWEIGHT_QA_VERSION
        assert qa["candidate"] is None and qa["preview"] is None and "delivery_summary" not in qa
        assert all(qa["checks"][name]["status"] == "not_performed" for name in FULL_ONLY_CHECKS)
        assert success(await client.post(qa_path, headers=ALICE, json=payload)) == qa
        assert success(await client.get(qa_path, headers=ALICE)) == qa

        assert (await client.get(task + "/delivery/download", headers=ALICE)).status_code == 409
        assert (await client.get(qa_path + "/preview", headers=ALICE)).status_code == 404
        assert (await client.post(qa_path + "/visual-review", headers=ALICE, json={
            **payload, "expected_qa_id": qa["qa_id"], "candidate_sha256": "a" * 64, "preview_sha256": "b" * 64,
            "sheets": [{"sheet": SUMMARY, "outcome": "passed"}],
        })).status_code == 409
        review = await client.get(task + "/workbook/download", headers=ALICE)
        assert review.status_code == 200
        assert review.headers["x-workbook-status"] == "generated_awaiting_qa"
        assert sha256(review.content).hexdigest() == artifact["sha256"]

        # Full QA keeps its own records and execution; it never reuses the lightweight run.
        main.app.state.qa_engine = QAEngine("docker", None)
        full = success(await client.post(qa_path, headers=ALICE, json=payload))
        assert full["status"] == "blocked" and full["qa_mode"] == "full" and full["qa_id"] != qa["qa_id"]
        assert full["checks"]["recalculation"]["detail"] == "A local isolated workbook QA image is not configured."
        async with main.app.state.database_engine.connect() as connection:
            fingerprints = (await connection.scalars(
                select(execution_runs.c.input_sha256).where(execution_runs.c.operation == "workbook_qa")
            )).all()
        assert len(set(fingerprints)) == 2

        main.app.state.qa_engine = LightweightQAEngine()
        assert success(await client.get(qa_path, headers=ALICE)) == qa


async def lightweight_slack_run(client, fake):
    webhook = "/integrations/slack/events"
    start = event("EvStart", file_id="FSOURCE", caption="breakdown target 282.54")
    assert (await client.post(webhook, **signed(start))).status_code == 200
    await drain(fake)
    assert (await client.post(webhook, **signed(interaction(fake.button("ex_gst")), form=True))).status_code == 200
    await drain(fake)
    linked, = await rows(threads)
    return linked


@pytest.mark.anyio
@pytest.mark.parametrize("lose_response", [False, True], ids=["shared", "lost_share_response_confirmed"])
async def test_slack_shares_lightweight_workbook_once_as_uncertified_internal_review(
    slack_demo, configured_skill, monkeypatch, lose_response,  # noqa: F811
):
    monkeypatch.setattr(settings, "qa_mode", "lightweight")
    monkeypatch.setattr(classification_model, "propose", fixture_model)
    await setup_checkpoints(settings)
    fake = FakeSlack(slack_demo)
    fake.lose_final_response = lose_response
    fake.final_visibility = True

    async with service() as client:
        assert isinstance(main.app.state.qa_engine, LightweightQAEngine)
        linked = await lightweight_slack_run(client, fake)
        task = f"/tasks/{linked['task_id']}"
        qa = success(await client.get(task + "/delivery/qa", headers=ALICE))
        review = await client.get(task + "/workbook/download", headers=ALICE)
        # Re-running the conversation must not share the file twice.
        await drain(fake)

    assert qa["status"] == "ready_for_internal_review"
    file_id, = fake.staged
    assert fake.staged[file_id].endswith("（内部审核-未认证）.xlsx")
    assert fake.uploads[file_id] == review.content
    assert sha256(fake.uploads[file_id]).hexdigest() == qa["artifact_sha256"]
    assert list(fake.shared) == [file_id]
    caption = fake.shared[file_id]["initial_comment"]
    assert "仅供内部审核" in caption and "未经完整 QA 认证" in caption
    assert "Excel 公式重新计算" in caption and "视觉审核" in caption and "请勿转发给客户" in caption
    assert "已通过：" + ", ".join(LIGHTWEIGHT_CHECKS) in caption
    # The shared file is the labelled review workbook, not a delivery candidate.
    assert QABook(fake.uploads[file_id]).sheets[SUMMARY].cells["A2"]["text"] == REVIEW_TEXT
    texts = [message["text"] for message in fake.messages]
    assert not any("QA 阻止交付" in text or "已通过 QA" in text for text in texts)
    slack_files, = await rows(slack_file_receipts)
    assert slack_files["state"] == "sent"


@pytest.mark.anyio
async def test_internal_review_file_is_refused_for_stale_or_full_qa(task_runtime, configured_skill, monkeypatch):  # noqa: F811
    monkeypatch.setattr(classification_model, "propose", fixture_model)
    await setup_checkpoints(settings)
    async with service() as client:
        main.app.state.qa_engine = LightweightQAEngine()
        task, artifact = await start_delivery(client, SOURCE_BYTES)
        task_id = UUID(task.rsplit("/", 1)[-1])
        payload = {**START, "expected_artifact_id": artifact["artifact_id"]}
        qa = success(await client.post(task + "/delivery/qa", headers=ALICE, json=payload))
        resources = main.app.state

        file = await release.download_internal_review(task_id, resources, "alice")
        assert sha256(file.data).hexdigest() == qa["artifact_sha256"] == artifact["sha256"]
        assert file.workbook_status == "generated_awaiting_qa"
        identity = {
            "revision": qa["revision"], "expected_artifact_id": qa["artifact_id"],
            "expected_qa_id": qa["qa_id"], "artifact_sha256": qa["artifact_sha256"],
        }
        await release.verify_dispatch(task_id, identity, release.INTERNAL_REVIEW_STATUS, resources, "alice")
        for changed in ({"artifact_sha256": "0" * 64}, {"expected_qa_id": str(uuid4())}, {"revision": qa["revision"] + 1}):
            with pytest.raises(UseCaseError):
                await release.verify_dispatch(
                    task_id, {**identity, **changed}, release.INTERNAL_REVIEW_STATUS, resources, "alice",
                )
        # Another operator cannot read the task's review file.
        with pytest.raises(UseCaseError):
            await release.download_internal_review(task_id, resources, "bob")

        # Under full QA the current run is a blocked full run: no internal review file is available.
        main.app.state.qa_engine = QAEngine("docker", None)
        success(await client.post(task + "/delivery/qa", headers=ALICE, json=payload))
        with pytest.raises(UseCaseError) as refused:
            await release.download_internal_review(task_id, resources, "alice")
        assert refused.value.kind == FailureKind.CONFLICT
        with pytest.raises(UseCaseError):
            await release.verify_dispatch(task_id, identity, release.INTERNAL_REVIEW_STATUS, resources, "alice")
