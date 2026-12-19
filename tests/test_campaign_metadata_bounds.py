from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mncs_env.sessions import (
    CAMPAIGN_STATE_INPUT_MAX_BYTES,
    normalize_campaign_evidence,
)


def _reference(index: int, *, path: str | None = None) -> dict[str, str]:
    return {
        "identity": f"ev_bound_{index:02d}",
        "repository": "mncs-environment",
        "commit": f"{index + 1:040x}",
        "path": path or f"tests/evidence_{index:02d}.json",
        "sha256": f"{index + 1:064x}",
    }


def _non_git_reference() -> dict[str, str]:
    return {
        "identity": "ev_registered_local_project",
        "repository": "mncs-alpine",
        "version_control": "none",
        "project_identity": "mncs.local-project:mncs-alpine",
        "content_digest": "sha256:" + "a" * 64,
        "path": "evidence/receipt.json",
        "sha256": "b" * 64,
    }


def test_campaign_evidence_allows_growth_past_previous_transport_limit() -> None:
    references = [
        _reference(index, path=f"evidence/{'x' * 120}_{index:03d}.json")
        for index in range(128)
    ]
    encoded = json.dumps(references, sort_keys=True, separators=(",", ":")).encode()

    assert len(encoded) > 32 * 1024
    assert len(encoded) <= CAMPAIGN_STATE_INPUT_MAX_BYTES
    assert len(normalize_campaign_evidence(references)) == 128
    with pytest.raises(ValueError, match="at most 128 references"):
        normalize_campaign_evidence([*references, _reference(128)])


def test_campaign_evidence_remains_bounded_by_normalized_utf8_size() -> None:
    references = [
        _reference(index, path=f"evidence/{'x' * 470}_{index:03d}.json")
        for index in range(128)
    ]

    with pytest.raises(ValueError, match="bounded publication size"):
        normalize_campaign_evidence(references)


def test_environment_capability_observation_digest_rule_preserves_history() -> None:
    observation = _reference(1, path=(
        "evidence/environmental-capability/observation.json"
    ))
    observation.pop("sha256")

    # Legacy checkpoint history remains reconstructible and explicitly
    # unverified; only newly published environmental observations require a
    # digest.
    assert normalize_campaign_evidence([observation]) == [observation]
    with pytest.raises(ValueError, match="environmental-capability.*require sha256"):
        normalize_campaign_evidence(
            [observation], require_environmental_observation_sha256=True,
        )

    signed_observation = _reference(3, path=(
        "evidence/environmental-capability/observation.json"
    ))
    assert normalize_campaign_evidence(
        [signed_observation], require_environmental_observation_sha256=True,
    )[0]["sha256"] == signed_observation["sha256"]

    generic = _reference(2, path="evidence/compiler/source.json")
    generic.pop("sha256")
    normalized = normalize_campaign_evidence(
        [generic], require_environmental_observation_sha256=True,
    )
    assert normalized[0]["path"] == "evidence/compiler/source.json"
    assert "sha256" not in normalized[0]


def test_campaign_evidence_accepts_registered_non_git_pointer_without_commit() -> None:
    reference = _non_git_reference()

    assert normalize_campaign_evidence([reference]) == [reference]
    assert "commit" not in normalize_campaign_evidence([reference])[0]

    for invalid in (
        {key: value for key, value in reference.items() if key != "sha256"},
        {**reference, "commit": "a" * 40},
        {**reference, "version_control": "git"},
        {**reference, "content_digest": "a" * 64},
        {**reference, "path": "../receipt.json"},
    ):
        with pytest.raises(ValueError):
            normalize_campaign_evidence([invalid])


def test_campaign_evidence_rejects_registered_non_git_identity_collision() -> None:
    reference = _non_git_reference()
    conflicting = {
        **reference,
        "repository": "another-local-project",
        "project_identity": "mncs.local-project:another-local-project",
        "content_digest": "sha256:" + "c" * 64,
        "path": "evidence/other.json",
        "sha256": "d" * 64,
    }

    with pytest.raises(ValueError, match="duplicate campaign evidence identity"):
        normalize_campaign_evidence([reference, conflicting])
