"""Digest differentials use complete admitted envelopes and independent fields."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from apps.ai.action_contracts import ActionInputError
from apps.ai.action_payload import parse_payload

from ai.test_action_payload import payload_json

if TYPE_CHECKING:
    from apps.ai.action_payload import JSON


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("clinic_id", "20000000-0000-4000-8000-000000000003"),
        (
            "amounts",
            {
                "currency": "BRL",
                "centavos": "1",
                "direction": "debit",
                "allocations": [],
            },
        ),
    ],
)
def test_admitted_field_change_changes_the_digest(field: str, value: JSON) -> None:
    # Given two complete envelopes that differ in one independently listed field.
    data = payload_json()
    first = parse_payload(json.dumps(data))
    data[field] = value

    # When the changed envelope is admitted, not refused by its schema.
    second = parse_payload(json.dumps(data))

    # Then hashing must distinguish the changed bound value.
    assert first.data()[field] != second.data()[field]
    assert first.digest != second.digest


def test_reordered_mixed_authority_is_rejected_without_silent_sorting() -> None:
    # Given a valid canonical mixed-bundle authority array.
    data = payload_json()
    memberships = [
        {
            "id": "20000000-0000-4000-8000-000000000002",
            "role": "org_admin",
            "bundle_version": 1,
        },
        {
            "id": "10000000-0000-4000-8000-000000000001",
            "role": "clinic_admin",
            "bundle_version": 2,
        },
    ]
    data["approver_authority_snapshots"] = [
        {
            "user_id": "20000000-0000-4000-8000-000000000003",
            "permission": "tasks.assign",
            "memberships": memberships,
        }
    ]
    admitted = parse_payload(json.dumps(data))

    # When only the order changes, the same members cannot be silently normalized.
    memberships.reverse()
    with pytest.raises(ActionInputError):
        parse_payload(json.dumps(data))

    # The accepted bytes retain their original canonical order.
    assert (
        json.loads(admitted.canonical)["approver_authority_snapshots"][0][
            "memberships"
        ][0]["bundle_version"]
        == 1
    )
