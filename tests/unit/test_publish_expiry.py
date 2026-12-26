"""Board CORE #317 — one effective expiry per ``cna publish run``.

Every signed URL, the portal page and the access record must carry the same
UTC instant: ``now + TTL``, capped by an explicit ``--expires-at`` and by what
the storage signer grants (Azure: the delegation key's returned expiry and its
seven-day window). Storage is replaced by synthetic doubles; no URL here is a
real credential.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from cna.cli.main import cli
from cna.delivery_portal.access_manager import (
    AccessManager,
    InvalidExpiryError,
    SigningWindowError,
    parse_rfc3339,
)
from cna.delivery_portal.azure_blob_deployer import AzureBlobDeployer
from cna.delivery_portal.s3_deployer import S3Deployer

NOW = datetime(2026, 12, 22, 12, 0, 0, 500_000, tzinfo=UTC)
SEVEN_DAYS = timedelta(days=7)
ENGAGEMENT_ID = "acme-20261222-0001"


def _iso_z(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Synthetic storage doubles ─────────────────────────────────────────────────


class FakeS3Client:
    def __init__(self) -> None:
        self.presign_calls: list[dict] = []
        self.uploaded: dict[str, bytes] = {}

    def put_bucket_cors(self, **_kwargs) -> None:
        pass

    def upload_file(self, filename, _bucket, key, **_kwargs) -> None:
        self.uploaded[key] = Path(filename).read_bytes()

    def generate_presigned_url(self, _op, Params, ExpiresIn):  # noqa: N803
        self.presign_calls.append({"key": Params["Key"], "expires_in": ExpiresIn})
        return f"https://synthetic.invalid/{Params['Key']}?X-Amz-Signature=SYNTHETIC"


class FakeBlobService:
    """Grants a delegation key up to ``grant_until`` (default: whatever is asked)."""

    def __init__(self, grant_until: datetime | None = None, signed_expiry=...) -> None:
        self.grant_until = grant_until
        self.signed_expiry = signed_expiry
        self.key_requests: list[tuple[datetime, datetime]] = []
        self.uploaded: dict[str, bytes] = {}

    def get_user_delegation_key(self, key_start_time, key_expiry_time):
        self.key_requests.append((key_start_time, key_expiry_time))
        if self.signed_expiry is not ...:
            expiry = self.signed_expiry
        else:
            granted = min(key_expiry_time, self.grant_until or key_expiry_time)
            expiry = _iso_z(granted)
        return SimpleNamespace(signed_start=_iso_z(key_start_time), signed_expiry=expiry)

    def get_container_client(self, _name):
        service = self

        class _Blob:
            def __init__(self, name):
                self.name = name

            def upload_blob(self, data, **_kwargs):
                service.uploaded[self.name] = data.read()

        return SimpleNamespace(
            create_container=lambda **_kw: None,
            get_blob_client=_Blob,
        )


@pytest.fixture
def sas_calls():
    """Capture generate_blob_sas arguments instead of signing anything."""
    calls: list[dict] = []

    def _fake_generate_blob_sas(**kwargs):
        calls.append(kwargs)
        return "sig=SYNTHETIC"

    with patch("azure.storage.blob.generate_blob_sas", _fake_generate_blob_sas):
        yield calls


def _azure(service: FakeBlobService, ttl_hours: int = 168) -> AzureBlobDeployer:
    with patch.object(AzureBlobDeployer, "_make_client", return_value=service):
        return AzureBlobDeployer("acct", "cont", sas_ttl_hours=ttl_hours)


def _s3(client: FakeS3Client, ttl_seconds: int = 168 * 3600) -> S3Deployer:
    with patch.object(S3Deployer, "_make_client", return_value=client):
        return S3Deployer(bucket="bucket", prefix="p", presigned_ttl_seconds=ttl_seconds)


# ── Explicit expiry parsing and resolution ────────────────────────────────────


class TestParseRfc3339:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2026-12-23T08:00:00Z", datetime(2026, 12, 23, 8, tzinfo=UTC)),
            ("2026-12-23t08:00:00z", datetime(2026, 12, 23, 8, tzinfo=UTC)),
            ("2026-12-23T02:00:00-06:00", datetime(2026, 12, 23, 8, tzinfo=UTC)),
            ("2026-12-23T08:00:00.123456789Z", datetime(2026, 12, 23, 8, 0, 0, 123456, UTC)),
        ],
    )
    def test_accepts_rfc3339_and_normalises_to_utc(self, value, expected):
        assert parse_rfc3339(value) == expected

    @pytest.mark.parametrize(
        "value",
        [
            "2026-12-23T08:00:00",  # naive: no offset to anchor it
            "2026-12-23",
            "1798012800",
            "2026-02-30T08:00:00Z",  # not a calendar date
            "2026-12-23T08:00:00Z\n",
            "https://synthetic.invalid/x?sig=SYNTHETIC",
            "9999-12-31T23:59:59-23:59",  # overflows past year 9999 in UTC
            "0001-01-01T00:00:00+23:59",
        ],
    )
    def test_refuses_anything_else_without_echoing_it(self, value):
        with pytest.raises(InvalidExpiryError) as info:
            parse_rfc3339(value)
        assert value.strip() not in str(info.value)


class TestResolveDeadline:
    def test_explicit_expiry_caps_the_ttl(self):
        issued, deadline, ttl = AccessManager.resolve_deadline(
            168, expires_at=NOW + timedelta(hours=2), now=NOW
        )
        assert issued == NOW
        assert deadline == (NOW + timedelta(hours=2)).replace(microsecond=0)
        assert ttl == 168

    def test_explicit_expiry_later_than_ttl_does_not_extend_it(self):
        _, deadline, _ = AccessManager.resolve_deadline(
            24, expires_at=NOW + timedelta(days=30), now=NOW
        )
        assert deadline == (NOW + timedelta(hours=24)).replace(microsecond=0)

    def test_without_explicit_expiry_the_ttl_is_unchanged(self):
        _, deadline, ttl = AccessManager.resolve_deadline(999, now=NOW)
        assert ttl == 168
        assert deadline == (NOW + SEVEN_DAYS).replace(microsecond=0)

    @pytest.mark.parametrize("delta", [timedelta(0), timedelta(seconds=-1), timedelta(hours=-3)])
    def test_an_expiry_at_or_before_now_is_refused(self, delta):
        with pytest.raises(InvalidExpiryError):
            AccessManager.resolve_deadline(168, expires_at=NOW + delta, now=NOW)

    def test_a_sub_second_future_expiry_floors_into_the_past_and_is_refused(self):
        whole = NOW.replace(microsecond=0)
        with pytest.raises(InvalidExpiryError):
            AccessManager.resolve_deadline(
                168, expires_at=whole + timedelta(microseconds=900_000), now=whole
            )

    def test_one_second_ahead_is_accepted(self):
        whole = NOW.replace(microsecond=0)
        _, deadline, _ = AccessManager.resolve_deadline(
            168, expires_at=whole + timedelta(seconds=1), now=whole
        )
        assert deadline == whole + timedelta(seconds=1)

    def test_a_naive_datetime_is_refused(self):
        with pytest.raises(InvalidExpiryError):
            AccessManager.resolve_deadline(168, expires_at=datetime(2027, 1, 1, 0, 0, 0), now=NOW)


# ── S3: one absolute deadline, backward compatible when unprepared ────────────


class TestS3Deadline:
    def test_unprepared_deployer_keeps_the_relative_ttl(self):
        client = FakeS3Client()
        deployer = _s3(client, ttl_seconds=3600)
        deployer.generate_presigned_url("p/a.html")
        assert client.presign_calls == [{"key": "p/a.html", "expires_in": 3600}]
        assert deployer.signing_deadline is None

    def test_prepared_deployer_signs_the_seconds_left_until_the_deadline(self):
        deployer = _s3(FakeS3Client())
        deadline = deployer.prepare_signing(NOW + timedelta(hours=2), now=NOW)
        assert deadline == (NOW + timedelta(hours=2)).replace(microsecond=0)
        whole = int(NOW.timestamp())
        # Counted from the whole second botocore signs in: no margin either way.
        assert deployer._expires_in(whole) == 7200
        assert deployer._expires_in(whole + 3600) == 3600

    def test_every_url_ends_at_the_deadline_whatever_second_it_is_signed_in(self):
        client = FakeS3Client()
        deployer = _s3(client)
        deadline = deployer.prepare_signing(NOW + timedelta(hours=2), now=NOW)
        clocks = (NOW.timestamp(), NOW.timestamp() + 1234.9)
        for clock in clocks:
            with patch("cna.delivery_portal.s3_deployer._epoch_now", return_value=clock):
                deployer.generate_presigned_url("p/a.html")
        expiries = {
            int(clock) + call["expires_in"]
            for clock, call in zip(clocks, client.presign_calls, strict=True)
        }
        assert expiries == {int(deadline.timestamp())}

    def test_a_signing_call_that_straddles_a_second_is_signed_again(self):
        client = FakeS3Client()
        deployer = _s3(client)
        deadline = deployer.prepare_signing(NOW + timedelta(hours=2), now=NOW)
        base = int(NOW.timestamp())
        # Before/after readings: 1st call crosses base -> base+1, 2nd stays in base+1.
        ticks = iter([base + 0.9, base + 1.1, base + 1.2, base + 1.8])
        with patch("cna.delivery_portal.s3_deployer._epoch_now", side_effect=lambda: next(ticks)):
            deployer.generate_presigned_url("p/a.html")
        assert [c["expires_in"] for c in client.presign_calls] == [
            int(deadline.timestamp()) - base,
            int(deadline.timestamp()) - base - 1,
        ]

    def test_signing_that_never_settles_in_one_second_fails_closed(self):
        deployer = _s3(FakeS3Client())
        deployer.prepare_signing(NOW + timedelta(hours=2), now=NOW)
        ticks = iter(float(int(NOW.timestamp()) + n) for n in range(100))
        with (
            patch("cna.delivery_portal.s3_deployer._epoch_now", side_effect=lambda: next(ticks)),
            pytest.raises(SigningWindowError),
        ):
            deployer.generate_presigned_url("p/a.html")

    def test_prepare_never_exceeds_the_deployer_ttl(self):
        deployer = _s3(FakeS3Client(), ttl_seconds=3600)
        deadline = deployer.prepare_signing(NOW + SEVEN_DAYS, now=NOW)
        assert deadline == (NOW + timedelta(hours=1)).replace(microsecond=0)

    def test_a_deadline_inside_the_minimum_window_is_refused(self):
        with pytest.raises(SigningWindowError):
            _s3(FakeS3Client()).prepare_signing(NOW + timedelta(minutes=4), now=NOW)

    def test_signing_after_the_deadline_fails_closed(self):
        deployer = _s3(FakeS3Client())
        deployer.prepare_signing(NOW + timedelta(minutes=10), now=NOW)
        with pytest.raises(SigningWindowError):
            deployer._expires_in(int((NOW + timedelta(minutes=10)).timestamp()))

    @pytest.mark.parametrize(
        ("signature_version", "expiry_field"), [("s3v4", "X-Amz-Date"), ("s3", "Expires")]
    )
    def test_a_real_botocore_url_expires_exactly_at_the_deadline(
        self, signature_version, expiry_field
    ):
        import botocore.session
        from botocore.config import Config

        session = botocore.session.get_session()
        session.set_credentials("AKIDEXAMPLE", "not-a-real-key")  # synthetic, never sent
        client = session.create_client(
            "s3", region_name="us-east-1", config=Config(signature_version=signature_version)
        )
        with patch.object(S3Deployer, "_make_client", return_value=client):
            deployer = S3Deployer(bucket="bucket", presigned_ttl_seconds=7 * 24 * 3600)
        deadline = deployer.prepare_signing(datetime.now(UTC) + timedelta(hours=2))
        query = dict(
            part.split("=", 1)
            for part in deployer.generate_presigned_url("k").split("?")[1].split("&")
        )
        assert expiry_field in query
        if "X-Amz-Date" in query:  # SigV4: relative to the signing time
            signed = datetime.strptime(query["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            expiry = signed + timedelta(seconds=int(query["X-Amz-Expires"]))
        else:  # SigV2 query auth: absolute epoch seconds
            expiry = datetime.fromtimestamp(int(query["Expires"]), UTC)
        assert expiry == deadline


# ── Azure: one delegation key, a legal window, the returned expiry respected ──


class TestAzureDeadline:
    def test_a_168h_ttl_keeps_the_key_inside_azures_seven_days(self, sas_calls):
        service = FakeBlobService()
        deployer = _azure(service)
        deadline = deployer.prepare_signing(NOW + SEVEN_DAYS, now=NOW)
        ((start, expiry),) = service.key_requests
        # Lowered by the skew so the key can still be backdated: honest, and
        # the page and record carry the lowered instant.
        assert (
            expiry == deadline == (NOW + SEVEN_DAYS - timedelta(minutes=5)).replace(microsecond=0)
        )
        assert expiry - start <= SEVEN_DAYS
        assert expiry <= NOW + SEVEN_DAYS
        assert start == (NOW - timedelta(minutes=5)).replace(microsecond=0)
        assert start.microsecond == expiry.microsecond == 0

    def test_a_failed_key_request_is_a_signing_error_before_any_sas(self, sas_calls):
        from azure.core.exceptions import HttpResponseError

        class FailingService(FakeBlobService):
            def get_user_delegation_key(self, key_start_time, key_expiry_time):
                raise HttpResponseError(message="synthetic")

        with pytest.raises(SigningWindowError):
            _azure(FailingService()).prepare_signing(NOW + timedelta(hours=2), now=NOW)
        assert sas_calls == []

    def test_an_unprepared_deployer_surfaces_the_original_sdk_error(self, sas_calls):
        # The API never prepares and classifies Azure SDK errors by type.
        from azure.core.exceptions import HttpResponseError

        class FailingService(FakeBlobService):
            def get_user_delegation_key(self, key_start_time, key_expiry_time):
                raise HttpResponseError(message="synthetic")

        with pytest.raises(HttpResponseError):
            _azure(FailingService()).generate_sas_token("index.html")
        assert sas_calls == []

    def test_a_sas_after_the_deadline_is_refused(self, sas_calls):
        deployer = _azure(FakeBlobService())
        deployer.prepare_signing(datetime.now(UTC) + timedelta(hours=1))
        deployer._deadline = datetime.now(UTC) - timedelta(seconds=1)
        with pytest.raises(SigningWindowError):
            deployer.generate_sas_token("index.html")
        assert sas_calls == []

    def test_a_short_deadline_keeps_the_full_clock_skew_backdate(self):
        service = FakeBlobService()
        _azure(service).prepare_signing(NOW + timedelta(hours=2), now=NOW)
        ((start, _),) = service.key_requests
        assert start == (NOW - timedelta(minutes=5)).replace(microsecond=0)

    def test_every_sas_shares_one_key_start_and_deadline(self, sas_calls, tmp_path):
        service = FakeBlobService()
        deployer = _azure(service)
        deadline = deployer.prepare_signing(datetime.now(UTC) + timedelta(hours=6))
        files = []
        for name in ("a.html", "b.pdf", "c.pptx"):
            (tmp_path / name).write_text(name)
            files.append(tmp_path / name)
        deployer.upload_all(files)
        deployer.generate_sas_token("index.html")
        assert len(service.key_requests) == 1
        assert {c["expiry"] for c in sas_calls} == {deadline}
        assert len({c["start"] for c in sas_calls}) == 1
        assert len({id(c["user_delegation_key"]) for c in sas_calls}) == 1

    def test_a_shorter_returned_key_expiry_lowers_the_deadline(self, sas_calls):
        now = datetime.now(UTC)
        granted = (now + timedelta(hours=3)).replace(microsecond=0)
        deployer = _azure(FakeBlobService(grant_until=granted))
        assert deployer.prepare_signing(now + timedelta(hours=10), now=now) == granted
        deployer.generate_sas_token("index.html")
        assert sas_calls[0]["expiry"] == granted

    @pytest.mark.parametrize("signed_expiry", [None, "", "not-a-time", "2026-12-23T08:00:00"])
    def test_an_undatable_key_fails_before_any_sas(self, signed_expiry, sas_calls):
        deployer = _azure(FakeBlobService(signed_expiry=signed_expiry))
        with pytest.raises(SigningWindowError):
            deployer.prepare_signing(NOW + timedelta(hours=2), now=NOW)
        assert sas_calls == []

    def test_a_key_that_already_expired_fails_before_any_sas(self, sas_calls):
        deployer = _azure(FakeBlobService(signed_expiry=_iso_z(NOW - timedelta(minutes=1))))
        with pytest.raises(SigningWindowError):
            deployer.prepare_signing(NOW + timedelta(hours=2), now=NOW)
        assert sas_calls == []

    def test_an_unprepared_deployer_still_signs_every_blob_to_one_deadline(self, sas_calls):
        service = FakeBlobService()
        deployer = _azure(service, ttl_hours=168)
        deployer.generate_sas_token("a.html")
        deployer.generate_sas_token("b.html")
        assert len(service.key_requests) == 1
        ((start, expiry),) = service.key_requests
        assert expiry - start <= SEVEN_DAYS
        assert {c["expiry"] for c in sas_calls} == {expiry}


# ── CLI: validate first, sign once, report the same instant everywhere ────────


class FakeStore:
    written: dict | None = None

    def __init__(self, engagement_id, data_dir) -> None:
        self._dir = Path(data_dir)

    def get_delivery_date(self, _engagement_id):
        return None

    def load_deliverable_manifest(self, _engagement_id):
        report = self._dir / "executive.html"
        report.write_text("<html>synthetic</html>")
        return {
            "records": [{"label": "Executive", "path": str(report), "format": "html", "lang": "en"}]
        }

    def load_findings_report_json(self, _engagement_id):
        raise FileNotFoundError

    def write_access_record(self, engagement_id, record) -> None:
        FakeStore.written = record


@pytest.fixture
def fake_store():
    FakeStore.written = None
    with patch("cna.core.persistence.EngagementStore", FakeStore):
        yield FakeStore


def _publish(tmp_path, *args):
    return CliRunner().invoke(
        cli,
        ["publish", "run", "--engagement-id", ENGAGEMENT_ID, *args, "--data-dir", str(tmp_path)],
        catch_exceptions=False,
    )


class TestPublishRunExpiry:
    def test_aws_explicit_expiry_reaches_every_url_the_page_and_the_record(
        self, tmp_path, fake_store
    ):
        client = FakeS3Client()
        expires_at = (datetime.now(UTC) + timedelta(hours=2)).replace(microsecond=0)
        record_file = tmp_path / "record.json"
        clock = datetime.now(UTC).timestamp()
        with (
            patch.object(S3Deployer, "_make_client", return_value=client),
            patch("cna.delivery_portal.s3_deployer._epoch_now", return_value=clock),
        ):
            result = _publish(
                tmp_path,
                "--cloud", "aws", "--bucket", "bucket",
                "--expires-at", _iso_z(expires_at),
                "--record-file", str(record_file),
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        record = json.loads(record_file.read_text("utf-8"))
        assert record == fake_store.written
        assert datetime.fromisoformat(record["expires_at"]) == expires_at
        assert "http" not in record_file.read_text("utf-8")
        # Every URL dies at the very instant the record, the page and stdout show.
        assert {int(clock) + c["expires_in"] for c in client.presign_calls} == {
            int(expires_at.timestamp())
        }
        assert len(client.presign_calls) == 2  # the deliverable and the portal page
        page = client.uploaded[f"{ENGAGEMENT_ID}/index.html"].decode()
        assert record["expires_at"] in page
        assert f"Expires: {record['expires_at']}" in result.output

    def test_aws_without_expires_at_keeps_the_ttl(self, tmp_path, fake_store):
        client = FakeS3Client()
        with patch.object(S3Deployer, "_make_client", return_value=client):
            result = _publish(tmp_path, "--cloud", "aws", "--bucket", "bucket")
        assert result.exit_code == 0, result.output
        assert fake_store.written["ttl_hours"] == 168
        assert all(168 * 3600 - 120 < c["expires_in"] <= 168 * 3600 for c in client.presign_calls)

    def test_azure_signs_everything_to_the_key_limited_deadline(
        self, tmp_path, fake_store, sas_calls
    ):
        granted = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=0)
        service = FakeBlobService(grant_until=granted)
        with patch.object(AzureBlobDeployer, "_make_client", return_value=service):
            result = _publish(
                tmp_path,
                "--cloud", "azure", "--storage-account", "acct",
                "--expires-at", _iso_z(granted + timedelta(hours=5)),
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert len(service.key_requests) == 1
        assert {c["expiry"] for c in sas_calls} == {granted}
        assert len(sas_calls) == 2
        assert datetime.fromisoformat(fake_store.written["expires_at"]) == granted
        assert fake_store.written["expires_at"] in service.uploaded["index.html"].decode()

    @pytest.mark.parametrize(
        "bad",
        ["2020-01-01T00:00:00Z", "2030-01-01T00:00:00", "tomorrow", "2030-13-01T00:00:00Z"],
    )
    def test_invalid_expiry_fails_before_any_storage_client_exists(self, tmp_path, bad):
        with (
            patch("cna.core.persistence.EngagementStore") as store,
            patch.object(S3Deployer, "_make_client") as make_client,
        ):
            result = CliRunner().invoke(
                cli,
                ["publish", "run", "--engagement-id", ENGAGEMENT_ID, "--cloud", "aws",
                 "--bucket", "bucket", "--expires-at", bad, "--data-dir", str(tmp_path)],
            )  # fmt: skip
        assert result.exit_code == 2
        assert "--expires-at" in result.output
        assert bad not in result.output
        make_client.assert_not_called()
        store.assert_not_called()

    def test_an_expiry_inside_the_minimum_window_fails_before_any_upload(
        self, tmp_path, fake_store
    ):
        client = FakeS3Client()
        soon = datetime.now(UTC) + timedelta(minutes=2)
        with patch.object(S3Deployer, "_make_client", return_value=client):
            result = _publish(
                tmp_path, "--cloud", "aws", "--bucket", "bucket", "--expires-at", _iso_z(soon)
            )
        assert result.exit_code == 1
        assert client.uploaded == {}
        assert client.presign_calls == []
        assert fake_store.written is None

    def test_a_failed_record_file_write_still_prints_the_url_then_fails(self, tmp_path, fake_store):
        client = FakeS3Client()
        with patch.object(S3Deployer, "_make_client", return_value=client):
            result = _publish(
                tmp_path,
                "--cloud", "aws", "--bucket", "bucket",
                "--record-file", str(tmp_path / "missing-dir" / "record.json"),
            )  # fmt: skip
        assert result.exit_code == 1
        assert "Portal URL: https://synthetic.invalid/" in result.output

    def test_a_signer_refusal_fails_before_any_upload(self, tmp_path, fake_store, sas_calls):
        service = FakeBlobService(signed_expiry=_iso_z(datetime.now(UTC) - timedelta(hours=1)))
        with patch.object(AzureBlobDeployer, "_make_client", return_value=service):
            result = CliRunner().invoke(
                cli,
                ["publish", "run", "--engagement-id", ENGAGEMENT_ID, "--cloud", "azure",
                 "--storage-account", "acct", "--data-dir", str(tmp_path)],
            )  # fmt: skip
        assert result.exit_code == 1
        assert service.uploaded == {}
        assert sas_calls == []
        assert fake_store.written is None


class _RelativePathStore(FakeStore):
    """A store extracted from a bundle: record paths are engagement-relative (CORE #351)."""

    def engagement_dir(self, engagement_id):
        return self._dir / engagement_id

    def load_deliverable_manifest(self, engagement_id):
        report = self.engagement_dir(engagement_id) / "reports" / "executive.html"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("<html>synthetic</html>")
        return {"path_base": "engagement",
                "records": [{"label": "Executive", "path": "reports/executive.html",
                             "format": "html", "lang": "en"}]}  # fmt: skip


class _WorkingDirPathStore(_RelativePathStore):
    """`cna report generate` output: record paths relative to the working directory."""

    def load_deliverable_manifest(self, engagement_id):
        report = Path("cwd-reports") / "executive.html"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("<html>synthetic</html>")
        return {"records": [{"label": "Executive", "path": str(report),
                             "format": "html", "lang": "en"}]}  # fmt: skip


def test_bundle_relative_record_paths_resolve_against_the_engagement_dir(tmp_path):
    client = FakeS3Client()
    with (
        patch("cna.core.persistence.EngagementStore", _RelativePathStore),
        patch.object(S3Deployer, "_make_client", return_value=client),
    ):
        result = _publish(tmp_path, "--cloud", "aws", "--bucket", "bucket")
    assert result.exit_code == 0, result.output
    assert f"{ENGAGEMENT_ID}/executive.html" in client.uploaded


def test_unmarked_relative_record_paths_keep_their_working_directory_base(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeS3Client()
    with (
        patch("cna.core.persistence.EngagementStore", _WorkingDirPathStore),
        patch.object(S3Deployer, "_make_client", return_value=client),
    ):
        result = _publish(tmp_path, "--cloud", "aws", "--bucket", "bucket")
    assert result.exit_code == 0, result.output
    assert f"{ENGAGEMENT_ID}/executive.html" in client.uploaded


class _EscapingBundleStore(_RelativePathStore):
    """A marked bundle manifest whose record climbs out of the engagement."""

    def load_deliverable_manifest(self, engagement_id):
        outside = self._dir / "outside.html"
        outside.write_text("<html>not in the bundle</html>")
        return {"path_base": "engagement",
                "records": [{"label": "x", "path": "../outside.html",
                             "format": "html", "lang": "en"}]}  # fmt: skip


def test_a_marked_manifest_cannot_name_a_path_outside_the_engagement(tmp_path):
    client = FakeS3Client()
    with (
        patch("cna.core.persistence.EngagementStore", _EscapingBundleStore),
        patch.object(S3Deployer, "_make_client", return_value=client),
    ):
        result = _publish(tmp_path, "--cloud", "aws", "--bucket", "bucket")
    assert result.exit_code == 3
    assert client.uploaded == {}
