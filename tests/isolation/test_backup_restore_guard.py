from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from apps.identity.enterprise_contract import TABLES as ENTERPRISE_TABLES
from ops.testing import (
    restore_container,
    restore_contract,
    restore_transport,
    restore_verification,
    tls_materializer,
)
from ops.testing.restore_queries import EQUALITY_RELATIONS
from ops.testing.tls_contract import POSTGRES_IMAGE

if TYPE_CHECKING:
    from pathlib import Path

SYNTHETIC_CREDENTIAL = "synthetic-private-password"


class _SuccessfulProcess:
    async def wait(self) -> int:
        return 0


def test_fixed_manifest_and_postgresql_commands_are_closed() -> None:
    assert (
        tuple(
            f"clinic_app.{relation}" for relation in restore_contract.DOMAIN_RELATIONS
        )
        == restore_contract.TABLE_DATA
    )
    # The Wave D catalog plus 12 journal, 5 PSP, 3 fiscal, 16 insurance, 4
    # analytics, 7 subscription, 12 inventory, 7 CRM, 7 import and 9 partner and
    # export tables, the RNDS submission log, identity 0050's resolver-owned TOTP
    # seed store, identity 0051's 10 enterprise tables and identity 0052's
    # delegate-access log plus billing 0015's transfer-line claim and comms
    # 0019's resolver-only provider MAC secret store has 303 domain relations.
    # The store is restored with
    # its device so a restore never strands an authenticator, and every
    # enterprise relation is derived from source.
    # tests/infra/test_recovery_manifest.py independently proves completeness
    # against the live migrated catalog.
    assert len(restore_contract.DOMAIN_RELATIONS) == 303
    assert "clinic_app.billing_transferconfirmation" in restore_contract.TABLE_DATA
    assert "clinic_app.comms_providermacsecret" in restore_contract.TABLE_DATA
    assert set(ENTERPRISE_TABLES) <= set(restore_contract.DOMAIN_RELATIONS)
    assert "clinic_app.identity_totpsecret" in restore_contract.TABLE_DATA
    assert "clinic_app.prescription_prescriptionissuance" in restore_contract.TABLE_DATA
    assert "clinic_app.prescription_sncrnumberallocation" in restore_contract.TABLE_DATA
    assert len(set(restore_contract.DOMAIN_RELATIONS)) == len(
        restore_contract.DOMAIN_RELATIONS
    )
    assert {
        "ai_actionexecution",
        "ai_actionproposal",
        "ai_actionreceipt",
        "ai_agentpolicyversion",
        "ai_agentrun",
        "ai_aiartifact",
        "ai_aicircuit",
        "ai_aiinvocation",
        "ai_approval",
        "ai_compensation",
        "ai_gatewayswitch",
        "ai_modelconfiguration",
    } <= set(restore_contract.DOMAIN_RELATIONS)
    assert "clinic_app.identity_patientdelegategrant" in restore_contract.TABLE_DATA
    assert "clinic_app.identity_userpreference" in restore_contract.TABLE_DATA
    assert {
        "scribe_audiochunk",
        "scribe_captureepoch",
        "scribe_chunktranscription",
        "scribe_recordingcommand",
        "scribe_recordingsession",
        "scribe_transcriptsegment",
        "scribe_transcriptversion",
    } <= set(restore_contract.DOMAIN_RELATIONS)
    assert set(restore_contract.TARGET_SEEDED_RELATIONS) == {
        "prescription_prescriptionclasspolicy",
        "providers_capabilityversion",
        "providers_providercapability",
    }
    assert {
        "providers_activationrecord",
        "providers_capabilityapproval",
        "providers_healthevent",
    } <= set(restore_contract.REQUIRED_EMPTY)
    assert set(restore_contract.EXCLUDED_RELATIONS) == {
        *restore_contract.TARGET_OWNED_RELATIONS,
        *restore_contract.REQUIRED_EMPTY,
    }
    assert set(restore_contract.DOMAIN_RELATIONS).isdisjoint(
        restore_contract.EXCLUDED_RELATIONS
    )
    assert "clinic_app.tenancy_tenantdatakey" in restore_contract.TABLE_DATA
    assert "clinic_app.ehr_clinicalattachment" in restore_contract.TABLE_DATA
    assert "clinic_app.prescription_signatureoperation" in restore_contract.TABLE_DATA
    assert "clinic_app.billing_paymentevent" in restore_contract.TABLE_DATA
    assert restore_contract.SEQUENCE_SET == (
        "clinic_app.audit_event_seq_seq",
        "clinic_app.otp_static_staticdevice_id_seq",
        "clinic_app.otp_totp_totpdevice_id_seq",
        "clinic_app.scheduling_waitlistentry_id_seq",
        "clinic_app.teleconsult_teleconsultevent_id_seq",
    )
    dump = restore_contract.dump_argv("clinic_source")
    assert dump[:5] == (
        "pg_dump",
        "--data-only",
        "--format=custom",
        "--column-inserts",
        "--strict-names",
    )
    assert "--no-owner" not in dump
    assert dump[-1] == "clinic_source"
    restore = restore_contract.restore_argv("clinic_restore")
    assert restore[:10] == (
        "pg_restore",
        "--schema=clinic_app",
        "--strict-names",
        "--data-only",
        "--no-owner",
        "--no-acl",
        "--single-transaction",
        "--exit-on-error",
        "--disable-triggers",
        "--dbname=clinic_restore",
    )
    assert all(
        "clinic_app." not in item for item in restore if item.startswith("--table=")
    )


def test_materializer_prefers_the_cached_pinned_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[tuple[str, ...]] = []

    async def create_process(*argv: str, **_options: object) -> _SuccessfulProcess:
        commands.append(argv)
        return _SuccessfulProcess()

    monkeypatch.setattr(
        asyncio,
        "create_subprocess_exec",
        create_process,
    )

    assert asyncio.run(tls_materializer._pull_postgres()) == 0
    assert commands == [
        (
            "/usr/bin/docker",
            "image",
            "inspect",
            POSTGRES_IMAGE,
        )
    ]


def test_toc_and_source_scope_reject_before_restore() -> None:
    toc = """;
1; 0 0 TABLE DATA clinic_app identity_user clinic_owner
2; 0 0 SEQUENCE SET clinic_app audit_event_seq_seq clinic_owner
"""
    assert restore_contract.normalize_toc(toc) == (
        "SEQUENCE SET clinic_app.audit_event_seq_seq",
        "TABLE DATA clinic_app.identity_user",
    )
    with pytest.raises(restore_contract.RestoreContractError, match="manifest"):
        restore_contract.require_exact_toc(toc)

    clean = restore_contract.SourceScope(
        active_writer_count=0,
        empty_relation_counts=dict.fromkeys(restore_contract.REQUIRED_EMPTY, 0),
        foreign_audit_organization_count=0,
        identity_user_count=4,
        organization_count=1,
        tenant_data_key_count=1,
        totp_without_identity_count=0,
        unexpected_domain_relations=(),
        users_without_role_count=0,
    )
    restore_contract.require_source_scope(clean)
    restore_contract.require_source_scope(
        replace(
            clean,
            users_without_role_count=1,
            directory_users_without_role_count=1,
        )
    )
    with pytest.raises(restore_contract.RestoreContractError, match="identity"):
        restore_contract.require_source_scope(
            replace(clean, users_without_role_count=1)
        )
    with pytest.raises(restore_contract.RestoreContractError, match="identity"):
        restore_contract.require_source_scope(
            replace(clean, directory_users_without_role_count=1)
        )
    with pytest.raises(restore_contract.RestoreContractError, match="data key"):
        restore_contract.require_source_scope(replace(clean, tenant_data_key_count=0))
    with pytest.raises(restore_contract.RestoreContractError, match="organization"):
        restore_contract.require_source_scope(replace(clean, organization_count=2))
    with pytest.raises(restore_contract.RestoreContractError, match="empty"):
        restore_contract.require_source_scope(
            replace(
                clean,
                empty_relation_counts={
                    **clean.empty_relation_counts,
                    "tenancy_tenantprobe": 1,
                },
            )
        )


def test_archive_is_private_hashed_and_checked_before_target_input(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "recovery.dump"
    sidecar = tmp_path / "recovery.dump.sha256"

    restore_transport.write_private_archive(archive, b"synthetic-custom-archive")
    restore_transport.write_hash_sidecar(archive, sidecar)

    assert archive.stat().st_mode & 0o777 == 0o600
    assert sidecar.stat().st_mode & 0o777 == 0o600
    restore_transport.verify_hash_sidecar(archive, sidecar)
    archive.write_bytes(b"corrupt")
    with pytest.raises(restore_contract.RestoreContractError, match="SHA-256"):
        restore_transport.verify_hash_sidecar(archive, sidecar)


def test_postgresql_clients_run_only_inside_the_exact_container() -> None:
    calls: list[tuple[tuple[str, ...], bytes | None, dict[str, str]]] = []
    responses = iter(
        (
            b"pg_dump (PostgreSQL) 16.14\n",
            b"pg_restore (PostgreSQL) 16.14\n",
            b"160014\n",
        )
    )

    def run(
        argv: tuple[str, ...], standard_input: bytes | None, environment: dict[str, str]
    ) -> bytes:
        calls.append((argv, standard_input, environment))
        return next(responses)

    client = restore_container.ContainerPostgres(
        container_id="a" * 64,
        database="clinic_source",
        password=SYNTHETIC_CREDENTIAL,
        runner=run,
    )

    assert client.require_postgresql_16_14() == restore_container.VersionEvidence(
        dump_client="16.14",
        restore_client="16.14",
        server="16.14",
    )
    assert all(
        call[0][:5] == ("/usr/bin/docker", "exec", "-i", "--env", "PGPASSWORD")
        for call in calls
    )
    assert all(call[0][5] == "a" * 64 for call in calls)
    assert all(
        call[2]
        == {
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PATH": "/usr/bin:/bin",
            "PGPASSWORD": SYNTHETIC_CREDENTIAL,
            "TZ": "UTC",
        }
        for call in calls
    )
    assert all(
        SYNTHETIC_CREDENTIAL not in argument for call in calls for argument in call[0]
    )


def test_target_migrations_and_read_only_fingerprints_must_equal_source() -> None:
    source_leaves = "audit|0005\nidentity|0005\nscheduling|0002\n"
    restore_verification.require_equal_migration_leaves(source_leaves, source_leaves)
    with pytest.raises(restore_contract.RestoreContractError, match="migration leaf"):
        restore_verification.require_equal_migration_leaves(
            source_leaves,
            "audit|0005\nidentity|0005\n",
        )

    source = dict.fromkeys(EQUALITY_RELATIONS, "a" * 32)
    restore_verification.require_equal_fingerprints(source, dict(source))
    with pytest.raises(
        restore_contract.RestoreContractError, match="read-only equality"
    ):
        restore_verification.require_equal_fingerprints(
            source,
            {**source, "identity_user": "b" * 32},
        )
