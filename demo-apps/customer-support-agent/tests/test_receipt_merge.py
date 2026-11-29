"""Test: a receipt write never loses another run's record of a live resource.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_receipt_merge

Notebook 05 built its apps receipt from a literal each run and wrote the whole file at
Step 6:

    apps_receipt = {"knowledge_base": None, "triage_endpoint": None}
    ...
    apps_path.write_text(json.dumps(apps_receipt, ...))

Step 11 then added an "orchestration" entry for a deployed AgentCore runtime. So the next
run's Step 6 erased it. Observed live: the runtime READY and billing, and
`"orchestration": null` on disk, with notebook 99 unable to find anything to delete.

This is the leak `config.state_path`'s docstring warns about, reached by sequential runs
rather than by two namespaces.

The rule `update_receipt` enforces: an entry is replaced only by a TRUTHY value. Removing
an entry belongs to teardown, once the resource is gone. Keeping a stale entry costs one
failed delete whose reason notebook 99 records; dropping a live one costs a resource
nothing can find.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-receipt-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import config  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


def _path(name: str = "receipt.json") -> pathlib.Path:
    p = _TMP / name
    if p.exists():
        p.unlink()
    return p


RUNTIME = {"agent_runtime_id": "aim363_orchestrator-EXAMPLE123",
           "agent_runtime_arn": "arn:aws:bedrock-agentcore:us-west-2:1:runtime/x",
           "reused": False}
ENDPOINT = {"endpoint_name": "hf-qwen-123", "model_name": "hf-qwen-120", "reused": False}


# --------------------------------------------------------------------------


def test_the_original_sequence_no_longer_loses_the_runtime() -> None:
    """Replay the exact two-run sequence that orphaned a billing runtime."""
    p = _path()
    # Run A, step 6
    config.update_receipt(p, {"knowledge_base": {"knowledge_base_id": "KB1"},
                              "triage_endpoint": ENDPOINT})
    # Run A, step 11
    config.update_receipt(p, {"orchestration": RUNTIME})
    # Run B, step 6: a fresh literal with no orchestration key set
    merged = config.update_receipt(p, {"knowledge_base": {"knowledge_base_id": "KB1"},
                                       "triage_endpoint": None})
    check(merged.get("orchestration") == RUNTIME,
          "the runtime recorded by run A survives run B's step 6")
    check(merged["triage_endpoint"] == ENDPOINT,
          "and a None update does not erase the endpoint run A recorded")
    check(json.loads(p.read_text())["orchestration"]["agent_runtime_arn"]
          == RUNTIME["agent_runtime_arn"],
          "the file on disk carries the arn notebook 99 deletes by")


def test_truthy_values_do_overwrite() -> None:
    """A run that really created something must be able to update the entry."""
    p = _path()
    config.update_receipt(p, {"triage_endpoint": ENDPOINT})
    newer = {"endpoint_name": "hf-qwen-999", "model_name": "hf-qwen-996", "reused": False}
    merged = config.update_receipt(p, {"triage_endpoint": newer})
    check(merged["triage_endpoint"] == newer, "a non-empty value replaces the old entry")


def test_absent_key_is_added_even_when_empty() -> None:
    """A first write must establish the key, so the shape is predictable."""
    p = _path()
    merged = config.update_receipt(p, {"knowledge_base": None, "triage_endpoint": None})
    check(set(merged) == {"knowledge_base", "triage_endpoint"},
          "both keys exist after the first write")
    check(merged["knowledge_base"] is None, "and an absent resource reads as null")


def test_unreadable_receipt_does_not_lose_this_runs_ids() -> None:
    """A corrupt file is not a reason to drop what this run just created."""
    p = _path()
    p.write_text("{not json at all")
    merged = config.update_receipt(p, {"orchestration": RUNTIME})
    check(merged["orchestration"] == RUNTIME,
          "this run's entry is written over an unparseable receipt")
    check(json.loads(p.read_text())["orchestration"] == RUNTIME,
          "and the file is valid JSON afterwards")


def test_a_json_list_on_disk_is_not_merged_into() -> None:
    """Defensive: only an object is a receipt."""
    p = _path()
    p.write_text('["not", "a", "receipt"]')
    merged = config.update_receipt(p, {"orchestration": RUNTIME})
    check(merged == {"orchestration": RUNTIME},
          "a non-object receipt is replaced, not merged into")


def test_missing_file_is_created() -> None:
    p = _path("brand-new.json")
    check(not p.exists(), "the receipt does not exist yet")
    config.update_receipt(p, {"orchestration": RUNTIME})
    check(p.is_file(), "update_receipt creates it")


def test_unrelated_keys_are_preserved() -> None:
    """Notebook 04's publish receipt shape must survive an apps-receipt write."""
    p = _path()
    config.update_receipt(p, {"data_product": {"listing_id": "L1"}, "glue_tables": ["t1"]})
    merged = config.update_receipt(p, {"orchestration": RUNTIME})
    check(merged["data_product"] == {"listing_id": "L1"}, "an unrelated entry is kept")
    check(merged["glue_tables"] == ["t1"], "including a list value")


def main() -> int:
    print("test_receipt_merge: a write must not orphan another run's resources")
    try:
        test_the_original_sequence_no_longer_loses_the_runtime()
        test_truthy_values_do_overwrite()
        test_absent_key_is_added_even_when_empty()
        test_unreadable_receipt_does_not_lose_this_runs_ids()
        test_a_json_list_on_disk_is_not_merged_into()
        test_missing_file_is_created()
        test_unrelated_keys_are_preserved()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all receipt-merge checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
