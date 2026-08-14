"""Offline proof that each example input's app.bundle_id reaches the PUSH_API
app lookup byte-for-byte unchanged.

The chain under test (every hop is passthrough, none may rewrite identity):
  input.json app.bundle_id -> input_validator.to_concept -> aggregator_node
  -> plan.to_deploy_plan -> push_api_handler -> AscClient.find_app_id(bundle_id)

Regression anchor: a deploy run halted with "no app found for bundleId
'com.northlight.qrscan'" — the fix was pointing the example files at real
apps, which only works if the pipeline pushes exactly the file's bundle_id.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.execution.jobs import JobStore
from asc_pipeline.execution.plan import to_deploy_plan
from asc_pipeline.execution.push_api import push_api_handler
from asc_pipeline.generation.graph import run_manufacture
from asc_pipeline.halt import HaltForHuman
from asc_pipeline.console_importer import is_console_document, load_input
from asc_pipeline.input_validator import to_concept

from test_manufacture import GoodClient

# Every example, however many there are — the set grows as inputs are added, so
# this globs all of them rather than pinning a count that goes stale on each add.
EXAMPLES = sorted((Path(__file__).resolve().parents[1] / "examples").glob("[0-9]*.json"))


def _declared_bundle_id(path: Path) -> str:
    """The bundle_id as written in the file, in either input format."""
    doc = json.loads(path.read_text())
    if is_console_document(doc):
        for f in doc["app_level_info"]["fields"]:
            if f["field"] == "Bundle ID":
                return f.get("value", f.get("example_value"))
        raise AssertionError(f"{path.name}: console doc has no Bundle ID field")
    return doc["app"]["bundle_id"]


class LookupRecordingClient:
    """Stands in for AscClient; records the bundle_id find_app_id receives and
    reports no app, so push_api halts immediately after the lookup — the only
    call this test cares about."""

    def __init__(self):
        self.looked_up: list[str] = []

    async def find_app_id(self, bundle_id: str):
        self.looked_up.append(bundle_id)
        return None


def _plan_for(path: Path) -> dict:
    pi, _report = load_input(path)
    out = asyncio.run(run_manufacture(GoodClient(), to_concept(pi)))
    assert out["findings"] == [], f"{path.name}: {out['findings']}"
    return to_deploy_plan(
        out["submission"],
        primary_category=pi.app.primary_category,
        content_rights=pi.legal.content_rights_declaration,
        uses_non_exempt_encryption=pi.legal.uses_non_exempt_encryption,
        manual_submit=pi.deploy.manual_submit,
        skip_session=pi.deploy.skip_session,
        platform=pi.app.platform,
    )


def test_every_example_pushes_its_own_bundle_id():
    assert EXAMPLES, "no example files found"
    for path in EXAMPLES:
        declared = _declared_bundle_id(path)
        plan = _plan_for(path)
        assert plan["bundle_id"] == declared, path.name

        store = JobStore()
        store.create("j", {"plan": plan})
        asc = LookupRecordingClient()
        try:
            asyncio.run(push_api_handler(store.get("j"), asc))
            assert False, "expected HaltForHuman when the lookup returns no app"
        except HaltForHuman as e:
            assert repr(declared) in str(e)  # halt message names the exact id
        assert asc.looked_up == [declared], path.name


def test_each_bundle_id_appears_in_exactly_one_example():
    """SKU and metadata are immutable per app record, so two files declaring the
    same bundle id would be a contradiction, not two cases. Every example must
    carry a non-empty bundle id, unique across the set."""
    ids = [_declared_bundle_id(p) for p in EXAMPLES]
    assert all(i and i.strip() for i in ids), "an example has an empty bundle id"
    dupes = {i for i in ids if ids.count(i) > 1}
    assert not dupes, f"bundle ids reused across files: {sorted(dupes)}"


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")
