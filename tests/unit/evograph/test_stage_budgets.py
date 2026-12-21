import asyncio
import json

import pytest

from evograph.runtime import budgets

pytestmark = pytest.mark.unit


def test_unknown_started_attempt_consumes_budget_on_restart(tmp_path):
    path = tmp_path / "budget.json"
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sys; from pathlib import Path; from evograph.runtime.budgets import StageBudget; "
            "budget=StageBudget(Path(sys.argv[1]),stage='router',limit=2); "
            "scope=budget.invocation(1); scope.__enter__(); os._exit(0)",
            str(path),
        ],
        check=True,
    )
    restarted = budgets.StageBudget(path, stage="router", limit=2)
    assert restarted.value["attempts"][0]["status"] == "started"
    assert list(restarted.remaining()) == [2]
    with restarted.invocation(2):
        pass
    with pytest.raises(budgets.StageBudgetExhausted):
        budgets.StageBudget(path, stage="router", limit=2).remaining()
    assert len(json.loads(path.read_bytes())["attempts"]) == 2


def test_cancellation_survives_budget_receipt_storage_failure(tmp_path, monkeypatch):
    budget = budgets.StageBudget(tmp_path / "budget.json", stage="extract", limit=1)
    primary = asyncio.CancelledError("first")
    original = budgets.atomic_write

    def fail_receipt(path, data):
        if json.loads(data)["attempts"][-1]["status"] != "started":
            raise OSError("storage unavailable")
        original(path, data)

    monkeypatch.setattr(budgets, "atomic_write", fail_receipt)
    with pytest.raises(asyncio.CancelledError) as caught:
        with budget.invocation(1):
            raise primary
    assert caught.value is primary
    assert "OSError" in caught.value.__notes__[0]
    with pytest.raises(budgets.StageBudgetExhausted):
        budgets.StageBudget(budget.path, stage="extract", limit=1).remaining()


def test_resume_rejects_changed_allocation(tmp_path):
    path = tmp_path / "budget.json"
    budget = budgets.StageBudget(path, stage="edit", limit=1)
    with budget.invocation(1):
        pass
    with pytest.raises(ValueError, match="allocation changed"):
        budgets.StageBudget(path, stage="edit", limit=2)
