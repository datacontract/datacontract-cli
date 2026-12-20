import shutil
from pathlib import Path

import pytest

from datacontract.data_contract import DataContract
from datacontract.model.run import ResultEnum

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "invoice-to-cash"
CONTRACT = "invoice-to-cash.odcs.yaml"


def test_invoice_to_cash_example_passes(monkeypatch):
    monkeypatch.chdir(EXAMPLE)
    run = DataContract(data_contract_file=CONTRACT).test()
    assert run.has_passed(), run.checks
    assert {check.qualityId for check in run.checks if check.qualityId} == {
        "invoice-export-freshness",
        "payment-invoice-link",
    }


@pytest.mark.parametrize(
    ("filename", "previous", "replacement", "expected_id", "expected_field"),
    [
        ("payments.csv", "PAY-1002", "PAY-1001", None, "payment_id"),
        ("payments.csv", "PAY-1003,INV-1002", "PAY-1003,INV-9999", "payment-invoice-link", None),
        ("payments.csv", "INV-1002,EUR,9900", "INV-1002,USD,9900", "payment-invoice-link", None),
        ("invoices.csv", "2026-01-01,2026-01-02", "2025-12-31,2026-01-02", "invoice-export-freshness", None),
    ],
    ids=["duplicate-payment", "orphan-payment", "wrong-currency", "stale-extract"],
)
def test_invoice_to_cash_example_rejects_bad_exports(
    tmp_path, monkeypatch, filename, previous, replacement, expected_id, expected_field
):
    example = tmp_path / "invoice-to-cash"
    shutil.copytree(EXAMPLE, example)
    monkeypatch.chdir(example)
    path = example / "data" / filename
    original = path.read_text(encoding="utf-8")
    assert previous in original
    path.write_text(original.replace(previous, replacement), encoding="utf-8")

    run = DataContract(data_contract_file=CONTRACT).test()

    assert not run.has_passed()
    failures = [check for check in run.checks if check.result in {ResultEnum.failed, ResultEnum.error}]
    assert len(failures) == 1
    assert failures[0].result == ResultEnum.failed
    if expected_id is None:
        assert failures[0].type == "field_unique"
        assert failures[0].field == expected_field
    else:
        assert failures[0].qualityId == expected_id
