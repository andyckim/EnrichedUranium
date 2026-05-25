"""Salesforce oracle via formula-field shadowing.

For each (input_field, value) we set the field on the persistent test record,
then read every formula field that depends on that input in one SOQL query.
SF evaluates the formula fields for us — that's the ground truth.

All SF access goes through the `sf` CLI (already authenticated as the target
org alias). We shell out and parse --json. No SF SDK dependency.

PRIORVALUE/ISCHANGED can't be shadowed this way (formula fields have no prior
context) — those are out of scope for this oracle; see README Phase 6.
"""

import json
import subprocess

from .differ import _SF_ERROR

QATEST_OBJECT = "QATest__c"
TEST_RECORD_NAME = "QATEST-SWEEP-RECORD"
API_VERSION = "66.0"


class SfOracleError(RuntimeError):
    pass


def _sf(args, org):
    """Run an `sf` CLI command, return parsed --json result. Raises on CLI error."""
    cmd = ["sf"] + args + ["--target-org", org, "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        # Try to surface the structured error message if present.
        try:
            payload = json.loads(proc.stdout or proc.stderr)
            raise SfOracleError(payload.get("message", proc.stderr))
        except (json.JSONDecodeError, AttributeError):
            raise SfOracleError(proc.stderr or proc.stdout)
    return json.loads(proc.stdout)


def _sf_rest_patch(path, body, org):
    """Run a REST PATCH via the CLI. The JSON `body` is passed as a literal
    subprocess arg (no shell, so no quoting issues). A successful PATCH returns
    HTTP 204 with an empty body, so we check the exit code rather than parse.
    On error the CLI prints a JSON error body and exits non-zero."""
    cmd = ["sf", "api", "request", "rest", path, "--method", "PATCH",
           "--body", body, "--target-org", org]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SfOracleError(proc.stderr or proc.stdout)


def get_test_record_id(org):
    """Find the persistent test record, or raise with setup guidance."""
    res = _sf([
        "data", "query",
        "--query", f"SELECT Id FROM {QATEST_OBJECT} WHERE Name = '{TEST_RECORD_NAME}' LIMIT 1",
    ], org)
    records = res.get("result", {}).get("records", [])
    if not records:
        raise SfOracleError(
            f"No {QATEST_OBJECT} record named '{TEST_RECORD_NAME}'. "
            f"Deploy the test bed and create the record first — see README.md."
        )
    return records[0]["Id"]


def set_input_field(org, record_id, field_api, value):
    """Update one input field on the test record to `value` via a REST PATCH
    with a JSON body. JSON handles null, strings-with-spaces, bools, and numbers
    cleanly — the `sf data update record --values` string format can't (spaces
    break its parser and clearing typed fields to null is fragile).

    `value` is passed straight into JSON, so Python None → JSON null (clears the
    field to blank), True/False → JSON booleans, ints/floats → JSON numbers,
    strings → JSON strings preserving any whitespace.
    """
    body = json.dumps({field_api: value})
    _sf_rest_patch(
        f"/services/data/v{API_VERSION}/sobjects/{QATEST_OBJECT}/{record_id}",
        body, org,
    )


def read_formula_fields(org, record_id, field_apis):
    """SOQL the given formula fields for the test record. Returns
    {field_api: value}. A field that SF couldn't evaluate comes back as
    _SF_ERROR so the differ can classify it."""
    field_list = ", ".join(field_apis)
    res = _sf([
        "data", "query",
        "--query", f"SELECT {field_list} FROM {QATEST_OBJECT} WHERE Id = '{record_id}'",
    ], org)
    records = res.get("result", {}).get("records", [])
    if not records:
        raise SfOracleError(f"Test record {record_id} disappeared mid-sweep")
    row = records[0]
    out = {}
    for api in field_apis:
        # SF omits attributes key handling; missing field → treat as error.
        out[api] = row.get(api, _SF_ERROR)
    return out


def evaluate_batch(org, record_id, input_field, value, cases):
    """Set `input_field` to `value`, then read every formula field the cases
    depend on. Returns {field_api: sf_value} for this batch."""
    set_input_field(org, record_id, input_field, value)
    field_apis = sorted({c.spec.field_api for c in cases})
    return read_formula_fields(org, record_id, field_apis)
