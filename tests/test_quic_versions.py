"""Unit tests for version-negotiation evidence classification."""

from __future__ import annotations

import pytest

from app.quic_versions import (
    ProbeObservation,
    VERSION_1,
    VERSION_2,
    classify_observation,
    parse_version_spec,
    version_label,
    version_name,
)
from app.diagnostics import CLIENT_PROFILES, attempt_snapshot


def test_parse_version_spec_preserves_order_and_deduplicates():
    assert parse_version_spec("v2,v1") == [VERSION_2, VERSION_1]
    assert parse_version_spec("v1") == [VERSION_1]
    assert parse_version_spec("v1,v1,v2") == [VERSION_1, VERSION_2]
    with pytest.raises(ValueError):
        parse_version_spec("")
    with pytest.raises(ValueError):
        parse_version_spec("v3")


def test_version_formatting():
    assert version_name(VERSION_1) == "v1"
    assert version_name(VERSION_2) == "v2"
    assert version_name(None) == "—"
    assert "0x00000001" in version_label(VERSION_1)
    assert "0x6b3343cf" in version_label(VERSION_2)


def test_reselection_is_counted_within_a_single_attempt():
    observation = ProbeObservation(client_versions=[VERSION_2, VERSION_1])
    observation.first_initial_version = VERSION_2
    observation.initial_versions = [VERSION_2, VERSION_1]
    observation.version_negotiation_received = True
    observation.version_negotiation_versions = [VERSION_1]
    observation.handshake_completed = True
    observation.final_handshake_version = VERSION_1

    verdict = classify_observation(observation)
    assert verdict["outcome"] == "negotiated"
    assert verdict["reselect_observed"] is True
    assert verdict["reselect_within_attempt"] is True
    assert verdict["common_versions"] == [VERSION_1]


def test_vn_without_intersection_is_no_common_version():
    observation = ProbeObservation(client_versions=[VERSION_1])
    observation.first_initial_version = VERSION_1
    observation.initial_versions = [VERSION_1]
    observation.version_negotiation_received = True
    observation.version_negotiation_versions = [VERSION_2]
    observation.handshake_completed = False

    verdict = classify_observation(observation)
    assert verdict["outcome"] == "no_common_version"
    assert verdict["no_common_version"] is True
    assert verdict["reselect_within_attempt"] is False


def test_missing_handshake_and_no_vn_is_unverified():
    observation = ProbeObservation(client_versions=[VERSION_2, VERSION_1])
    observation.first_initial_version = VERSION_2
    observation.initial_versions = [VERSION_2]
    observation.handshake_completed = False
    observation.timed_out = True

    verdict = classify_observation(observation)
    assert verdict["outcome"] == "unverified"
    assert verdict["no_common_version"] is False


def test_vn_with_intersection_but_failed_handshake_is_incomplete():
    observation = ProbeObservation(client_versions=[VERSION_2, VERSION_1])
    observation.version_negotiation_received = True
    observation.version_negotiation_versions = [VERSION_1]
    observation.handshake_completed = False

    verdict = classify_observation(observation)
    assert verdict["outcome"] == "incomplete"
    assert verdict["no_common_version"] is False


def test_direct_handshake_is_not_reselection():
    observation = ProbeObservation(client_versions=[VERSION_2])
    observation.first_initial_version = VERSION_2
    observation.initial_versions = [VERSION_2]
    observation.handshake_completed = True
    observation.final_handshake_version = VERSION_2

    verdict = classify_observation(observation)
    assert verdict["outcome"] == "negotiated"
    assert verdict["reselect_within_attempt"] is False


def test_client_profiles_are_stable():
    assert [profile["key"] for profile in CLIENT_PROFILES] == [
        "v1_only",
        "v2_prefer_v1",
    ]
    assert CLIENT_PROFILES[0]["versions"] == [VERSION_1]
    assert CLIENT_PROFILES[1]["versions"] == [VERSION_2, VERSION_1]


def test_attempt_snapshot_shows_raw_evidence_and_verdict():
    observation = ProbeObservation(client_versions=[VERSION_2, VERSION_1])
    observation.first_initial_version = VERSION_2
    observation.initial_versions = [VERSION_2, VERSION_1]
    observation.version_negotiation_received = True
    observation.version_negotiation_versions = [VERSION_1]
    observation.handshake_completed = True
    observation.final_handshake_version = VERSION_1

    snapshot = attempt_snapshot(CLIENT_PROFILES[1], observation)
    assert snapshot["label"] == "客户端首选 v2、兼容 v1"
    assert snapshot["first_initial_version"] == VERSION_2
    assert snapshot["version_negotiation_versions"] == [VERSION_1]
    assert snapshot["final_handshake_version"] == VERSION_1
    assert snapshot["outcome"] == "reselect"
    assert snapshot["outcome_text"] == "同次连接内改选版本后完成"
    assert snapshot["reselect_within_attempt"] is True
    assert snapshot["version_negotiation_labels"] == [version_label(VERSION_1)]

