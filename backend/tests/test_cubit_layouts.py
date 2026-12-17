"""Estimating-export layouts: subtotal markup, footer labels and rows outside every total.

All workbooks, names and figures here are invented.
"""

from decimal import Decimal
from xml.sax.saxutils import escape

import pytest

from app.features.allocation.calculate import AllocationPolicy, allocate
from app.features.extraction.reader import extract_workbook
from app.features.qa.checks import inspect_lightweight, traced_source_amounts, LIGHTWEIGHT_CHECKS
from app.features.reconciliation.calculate import reconcile
from app.features.workbooks.generate import generate_workbook

WORKSHEET = "xl/worksheets/sheet1.xml"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SOURCE = {"mode": "source", "include": [], "exclude": []}
FEATURE = "outside_total_row:Trade Summary!E11"
ADDENDUM = "SUM(E8:E9)*(1+D7/100)"


def cell(ref, value):
    if value is None:
        return ""
    if isinstance(value, tuple):
        formula, cached = value
        return f'<c r="{ref}"><f>{escape(formula)}</f><v>{cached}</v></c>'
    if isinstance(value, str):
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>'
    return f'<c r="{ref}"><v>{value}</v></c>'


def estimate(addendum=(ADDENDUM, "165"), markup=10, adjustment=("Adjustment", -5), extra=None):
    """Columns: A description, B unit, C footer labels (no heading), D markup, E amount."""
    label, amount = adjustment
    rows = {
        1: {"A": "Tax basis", "B": "Excluding GST"},
        3: {"A": "Description", "B": "Unit", "D": "Markup", "E": "Total"},
        4: {"A": "Partition", "E": ("SUM(E5:E6)", "300")},
        5: {"A": "Wall lining", "B": "m2", "E": 200},
        6: {"A": "Insulation", "B": "m2", "E": 100},
        7: {"A": "Addendum glazing", "D": markup, "E": addendum},
        8: {"A": "Glass frame", "B": "m2", "E": 100},
        9: {"A": "Glass pane", "B": "m2", "E": 50},
        10: {"A": "Access panels", "B": "each", "E": 20},
        # Listed in the estimate but referenced by no total.
        11: {"A": "Feature panel", "B": "each", "E": 5},
        12: {"C": "Subtotal", "E": ("SUM(E4,E7,E10)", "485")},
        13: {"C": label, "E": amount} if label else {"B": "m2", "E": amount},
        14: {"C": "Total", "E": ("E12+E13", str(485 + amount))},
        **(extra or {}),
    }
    xml = "".join(
        f'<row r="{number}">' + "".join(cell(f"{column}{number}", value) for column, value in sorted(row.items())) + "</row>"
        for number, row in sorted(rows.items())
    )
    return f'<worksheet xmlns="{SHEET_NS}"><sheetData>{xml}</sheetData></worksheet>'.encode()


@pytest.fixture
def source(workbook_with):
    def build(**options):
        data = workbook_with({WORKSHEET: estimate(**options)})
        return data, extract_workbook(data)
    return build


def by_cell(report):
    return {row["reference"]["cell"]: row for row in report["selected_rows"]}


@pytest.mark.parametrize(("addendum", "markup", "basis"), [
    ((ADDENDUM, "165"), 10, "percent"),
    (("SUM(E8:E9)*(1+D7)", "165"), 0.1, "fraction"),
])
def test_subtotal_markup_applies_to_each_child_contribution(source, addendum, markup, basis):
    _, extraction = source(addendum=addendum, markup=markup)
    report = reconcile(extraction, SOURCE, {FEATURE: "excluded"})

    assert report["status"] == "ready_for_classification", report["issues"]
    assert Decimal(report["independently_calculated_total"]) == 480 and report["difference"] == "0.00"
    rows = by_cell(report)
    for ref, recorded, contribution in (("E8", "100", "110"), ("E9", "50", "55")):
        assert Decimal(rows[ref]["source_amount"]) == Decimal(recorded)
        assert Decimal(rows[ref]["contribution"]) == Decimal(contribution)
        assert rows[ref]["markup_treatment"] == "included"
        assert {"sheet": "Trade Summary", "cell": "D7"} in rows[ref]["markup_evidence"]
        group_markup, = rows[ref]["group_markups"]
        assert group_markup["basis"] == basis and Decimal(group_markup["factor"]) == Decimal("1.1")
    group, = [group for group in report["hierarchy"] if group["reference"]["cell"] == "E7"]
    assert group["markup"]["reference"] == {"sheet": "Trade Summary", "cell": "D7"}
    # Rows outside any markup keep the existing shape.
    assert "group_markups" not in rows["E5"]
    assert all("markup" not in item for item in report["hierarchy"] if item["reference"]["cell"] != "E7")
    assert sum(Decimal(row["contribution"]) for row in report["selected_rows"]) == Decimal("480")

    amounts = traced_source_amounts(report)
    assert {ref.cell: amounts[ref] for ref in amounts if ref.cell in {"E4", "E7", "E12"}} == {
        "E4": Decimal("300"), "E7": Decimal("165.0"), "E12": Decimal("485.0"),
    }


@pytest.mark.parametrize(("addendum", "code"), [
    # The markup must be the subtotal's own Markup cell.
    (("SUM(E8:E9)*(1+D8/100)", "165"), "unsupported_calculation_evidence"),
    (("SUM(E8:E9)*(1+B7/100)", "165"), "unsupported_calculation_evidence"),
    # The saved subtotal must agree with its marked-up children.
    ((ADDENDUM, "160"), "cached_amount_discrepancy"),
])
def test_subtotal_markup_needs_its_own_markup_and_a_matching_saved_amount(source, addendum, code):
    _, extraction = source(addendum=addendum)
    report = reconcile(extraction, SOURCE, {FEATURE: "excluded"})

    assert report["status"] == "blocked"
    assert code in {issue["code"] for issue in report["issues"]}
    assert {"sheet": "Trade Summary", "cell": "E7"} in [ref for issue in report["issues"] for ref in issue["evidence"]]


def test_footer_label_beside_the_amount_identifies_the_adjustment(source):
    _, extraction = source()
    report = reconcile(extraction, SOURCE, {FEATURE: "excluded"})

    adjustment = by_cell(report)["E13"]
    assert adjustment["description"] == "Adjustment"
    assert adjustment["description_reference"] == {"sheet": "Trade Summary", "cell": "C13"}
    assert adjustment["contribution"] == "-5"
    assert report["control"]["reference"] == {"sheet": "Trade Summary", "cell": "E14"}
    assert report["working_scope_total"] == "480.00"


def test_a_mapped_field_is_not_a_footer_label(source):
    _, extraction = source(adjustment=(None, -5))
    report = reconcile(extraction, SOURCE, {FEATURE: "excluded"})

    assert report["status"] == "blocked"
    issue, = [issue for issue in report["issues"] if issue["code"] == "unlabelled_contributing_amount"]
    assert issue["evidence"] == [{"sheet": "Trade Summary", "cell": "E13"}]


def test_row_outside_every_total_asks_the_operator(source):
    _, extraction = source()
    pending = reconcile(extraction, SOURCE, {})

    assert pending["status"] == "blocked" and pending["issues"] == []
    question, = pending["questions"]
    assert question["key"] == FEATURE and question["options"] == ["excluded", "authorized_addition"]
    assert question["evidence"] == [
        {"sheet": "Trade Summary", "cell": "E11"}, {"sheet": "Trade Summary", "cell": "A11"},
    ]

    excluded = reconcile(extraction, SOURCE, {FEATURE: "excluded"})
    assert excluded["working_scope_total"] == "480.00" and excluded["scope_additions"] == []
    outside, = excluded["outside_source_scope"]
    assert outside["reason"] == "operator_confirmed_outside_total" and outside["scope_kind"] is None

    added = reconcile(extraction, SOURCE, {FEATURE: "authorized_addition"})
    assert added["status"] == "ready_for_classification", added["issues"]
    assert added["working_scope_total"] == "485.00"
    addition, = added["scope_additions"]
    assert addition["reference"] == {"sheet": "Trade Summary", "cell": "E11"}
    assert addition["effect"] == "5" and addition["reason"] == "operator_authorized_addition"
    # The sheet states its tax basis, so the addition needs no further question.
    assert addition["gst_basis"] == "excluding_gst" and addition["gst_basis_origin"] == "workbook"

    # An API scope selection of the same row is not counted twice.
    both = reconcile(extraction, {**SOURCE, "include": ["Trade Summary!E11"]}, {FEATURE: "authorized_addition"})
    assert both["working_scope_total"] == "485.00" and len(both["scope_additions"]) == 1


def test_estimate_layout_passes_lightweight_workbook_qa(source):
    data, extraction = source()
    answers = {FEATURE: "authorized_addition"}
    recon = reconcile(extraction, SOURCE, answers)
    trades = {"E5": "Partition", "E6": "Partition", "E13": "Partition", "E8": "Glazing", "E9": "Glazing",
              "E10": "Access Panel", "E11": "Access Panel"}
    assignments = [
        {"row": f"Trade Summary!{item['reference']['cell']}", "trade": trades[item["reference"]["cell"]],
         "area": "Level 1", "amount": item[field], "scope_origin": origin,
         "protected_by_default": trades[item["reference"]["cell"]] == "Access Panel"}
        for collection, field, origin in (("selected_rows", "contribution", "in_source"),
                                          ("scope_additions", "effect", "authorized_addition"))
        for item in recon[collection]
    ]
    classification = {
        "assignments": assignments, "gst_basis": recon["gst_basis"],
        "working_scope_total": recon["working_scope_total"],
        "classified_total_exact": str(sum((Decimal(item["amount"]) for item in assignments), Decimal(0))),
    }
    target = Decimal("500.00")
    allocation = allocate(recon, classification, target, "excluding_gst", AllocationPolicy())
    assert allocation["status"] == "ready_for_workbook"
    assert sum(Decimal(value) for value in allocation["display"]["trade_totals"].values()) == target
    assert allocation["display"]["trade_totals"]["Access Panel"] == "25.00"

    generated = generate_workbook(data, extraction, recon, allocation)
    mapping = {item["original"]: item["copied"] for item in generated.report["source_sheets"]}
    inputs = {
        "extraction": extraction, "reconciliation": recon, "allocation": allocation,
        "classification": classification, "target": target, "gst_basis": "excluding_gst",
        "scope": SOURCE, "scope_answers": answers, "policy": AllocationPolicy().model_dump(),
    }
    result = inspect_lightweight(data, generated.data, inputs, mapping)
    assert {name: result.checks[name]["status"] for name in LIGHTWEIGHT_CHECKS} == dict.fromkeys(
        LIGHTWEIGHT_CHECKS, "passed",
    ), {name: result.checks[name]["detail"] for name in LIGHTWEIGHT_CHECKS}
