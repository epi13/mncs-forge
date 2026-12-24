"""The fixture and packaged schema come from mncs-rights-provenance v0.3."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from mncs_forge.application.rights_provenance import assess_manifest

FIXTURE = Path(__file__).parent / "fixtures/rights-manifest-0.3.json"


def assess(document):
    return assess_manifest(document, config=SimpleNamespace(raw={}),
                           lifecycle=SimpleNamespace(native_status_aggregate=None),
                           development=SimpleNamespace(result_records=lambda _: []),
                           candidate_identity=document["artifact"]["id"], policy_mode="enforced")


def test_missing_evaluator_blocks_without_local_fallback(monkeypatch):
    monkeypatch.setitem(sys.modules, "mncs_rights_provenance.graph", None)
    result = assess(json.loads(FIXTURE.read_text()))
    assert result["contract_validation"] == "PASS"
    assert result["rights_basis_status"] == "UNKNOWN"
    assert result["policy"]["blocking"]


def test_full_rights_evaluator_and_identity():
    authority = pytest.importorskip("mncs_rights_provenance.manifest")
    document = json.loads(FIXTURE.read_text())
    identity = authority.compute_manifest_identity(document)
    document["manifest_identity"] = identity
    result = assess(document)
    projection = result["rights_release_projection"]
    assert projection["identity"] == identity
    assert len(projection["policy"]["gate_results"]) == 14
    assert projection["policy"]["outcome"] == "review-required"
    assert result["rights_basis_status"] == "UNKNOWN"
    assert result["policy"]["blocking"]
    document["manifest_identity"] = "0" * 64
    assert assess(document)["rights_basis_status"] == "FAIL"


def test_cycle_and_duplicate_id_are_not_accepted():
    pytest.importorskip("mncs_rights_provenance.policy")
    document = json.loads(FIXTURE.read_text())
    graph = document["provenance"]["graph"]
    graph["edges"].append({"from": "change", "to": "pressure", "relation": "resolves-gap"})
    result = assess(document)
    assert result["rights_basis_status"] == "FAIL"
    assert result["policy"]["blocking"]
    graph["edges"].pop()
    graph["nodes"].append(dict(graph["nodes"][0], label="another"))
    assert assess(document)["rights_basis_status"] == "FAIL"


def test_real_forge_scan_to_commons(tmp_path):
    commons = pytest.importorskip("mncs_commons.adapters.rights")
    from mncs_forge.application.license_evidence import scan_license_evidence

    (tmp_path / "pyproject.toml").write_text('[project]\nlicense="MIT"\n')
    evidence = scan_license_evidence(SimpleNamespace(root=tmp_path, project_identity="café"))
    result = commons.from_rights_evidence_record(evidence, subject_identity="project:café")
    assert result.record["details"]["forgeContentDigest"] == evidence["content_digest"]
    assert result.record["details"]["outcome"] == "UNKNOWN"
    evidence["scan_inputs"][0]["sha256"] = "0" * 64
    assert commons.from_rights_evidence_record(evidence, subject_identity="project:café").record is None
