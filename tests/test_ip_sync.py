from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import healthcheck
import ip_sync

PROJECT_ID = "5f1d7f5e9d9f6a1234567890"
COMMENT = "ip-sync"

ENV_KEYS = (
    "MONGO_ATLAS_PUBLIC_KEY",
    "MONGO_ATLAS_PRIVATE_KEY",
    "MONGO_ATLAS_CLIENT_ID",
    "MONGO_ATLAS_CLIENT_SECRET",
    "MONGO_ATLAS_GROUP_ID",
    "MONGO_ATLAS_BASE_URL",
    "CHECK_INTERVAL_SECONDS",
    "HTTP_TIMEOUT_SECONDS",
    "ACCESS_LIST_COMMENT",
    "IP_LOOKUP_URLS",
    "LOG_LEVEL",
    "DRY_RUN",
    "HEARTBEAT_FILE",
)


def fake_entry(
    ip_address: str | None = None,
    cidr_block: str | None = None,
    comment: str | None = None,
    aws_security_group: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        ip_address=ip_address,
        cidr_block=cidr_block,
        comment=comment,
        aws_security_group=aws_security_group,
    )


class FakeAccessList:
    """Minimal stand-in for pyatlassdk's ProjectIPAccessList resource."""

    def __init__(
        self,
        entries: list | None = None,
        page_size: int = ip_sync.PAGE_SIZE,
    ) -> None:
        self.entries = list(entries or [])
        self.page_size = page_size
        self.created: list[list[dict]] = []
        self.deleted: list[str] = []
        self.list_calls: list[int] = []

    def list_group_access_list_entries(self, group_id: str, **kwargs):
        page = kwargs.get("page_num", 1)
        self.list_calls.append(page)
        start = (page - 1) * self.page_size
        return SimpleNamespace(results=self.entries[start : start + self.page_size])

    def create_group_access_list_entry(self, group_id: str, body, **kwargs):
        payload = [item.model_dump(by_alias=True, exclude_unset=True) for item in body]
        self.created.append(payload)
        for item in body:
            self.entries.append(
                fake_entry(
                    ip_address=item.ip_address,
                    cidr_block=item.cidr_block,
                    comment=item.comment,
                )
            )
        return SimpleNamespace(results=[])

    def delete_group_access_list_entry(self, entry_value: str, group_id: str, **kwargs):
        self.deleted.append(entry_value)
        self.entries = [
            entry
            for entry in self.entries
            if (entry.ip_address or entry.cidr_block or entry.aws_security_group)
            != entry_value
        ]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENV_FILE", str(tmp_path / "does-not-exist.env"))


@pytest.fixture
def configured_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MONGO_ATLAS_PUBLIC_KEY", "public-key")
    monkeypatch.setenv("MONGO_ATLAS_PRIVATE_KEY", "private-key")
    monkeypatch.setenv("MONGO_ATLAS_GROUP_ID", PROJECT_ID)
    monkeypatch.setenv("HEARTBEAT_FILE", str(tmp_path / "heartbeat"))
    return monkeypatch


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def test_load_config_defaults(configured_env):
    config = ip_sync.load_config()

    assert config.group_id == PROJECT_ID
    assert config.interval_seconds == 300
    assert config.comment == COMMENT
    assert config.timeout_seconds == 10
    assert config.dry_run is False
    assert config.lookup_urls[0] == "https://api.ipify.org"
    assert config.log_level == "INFO"


def test_load_config_reads_custom_values(configured_env):
    configured_env.setenv("CHECK_INTERVAL_SECONDS", "900")
    configured_env.setenv("ACCESS_LIST_COMMENT", "home-ip")
    configured_env.setenv("IP_LOOKUP_URLS", "https://a.example/ip, https://b.example/ip")
    configured_env.setenv("DRY_RUN", "yes")
    configured_env.setenv("LOG_LEVEL", "debug")

    config = ip_sync.load_config()

    assert config.interval_seconds == 900
    assert config.comment == "home-ip"
    assert config.lookup_urls == ("https://a.example/ip", "https://b.example/ip")
    assert config.dry_run is True
    assert config.log_level == "DEBUG"


def test_load_config_supports_service_accounts(monkeypatch):
    monkeypatch.setenv("MONGO_ATLAS_CLIENT_ID", "client-id")
    monkeypatch.setenv("MONGO_ATLAS_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("MONGO_ATLAS_GROUP_ID", PROJECT_ID)

    config = ip_sync.load_config()

    assert config.public_key is None
    assert config.client_id == "client-id"


def test_missing_credentials_is_reported(monkeypatch):
    monkeypatch.setenv("MONGO_ATLAS_GROUP_ID", PROJECT_ID)

    with pytest.raises(ip_sync.ConfigError, match="missing Atlas credentials"):
        ip_sync.load_config()


def test_partial_api_key_is_reported(monkeypatch):
    monkeypatch.setenv("MONGO_ATLAS_PUBLIC_KEY", "only-public")
    monkeypatch.setenv("MONGO_ATLAS_GROUP_ID", PROJECT_ID)

    with pytest.raises(ip_sync.ConfigError, match="set both"):
        ip_sync.load_config()


def test_mixed_credentials_are_rejected(monkeypatch):
    monkeypatch.setenv("MONGO_ATLAS_PUBLIC_KEY", "public")
    monkeypatch.setenv("MONGO_ATLAS_PRIVATE_KEY", "private")
    monkeypatch.setenv("MONGO_ATLAS_CLIENT_ID", "client")
    monkeypatch.setenv("MONGO_ATLAS_CLIENT_SECRET", "secret")
    monkeypatch.setenv("MONGO_ATLAS_GROUP_ID", PROJECT_ID)

    with pytest.raises(ip_sync.ConfigError, match="not both"):
        ip_sync.load_config()


@pytest.mark.parametrize(
    ("name", "value", "match"),
    [
        ("MONGO_ATLAS_GROUP_ID", "not-a-project", "24-character"),
        ("CHECK_INTERVAL_SECONDS", "0", "greater than 0"),
        ("CHECK_INTERVAL_SECONDS", "soon", "must be a number"),
        ("ACCESS_LIST_COMMENT", "x" * 81, "at most 80"),
        ("IP_LOOKUP_URLS", "ftp://example.com/ip", "http"),
        ("DRY_RUN", "maybe", "boolean"),
        ("LOG_LEVEL", "TRACE", "logging level"),
        ("HTTP_TIMEOUT_SECONDS", "-1", "greater than 0"),
    ],
)
def test_invalid_values_are_rejected(configured_env, name, value, match):
    configured_env.setenv(name, value)

    with pytest.raises(ip_sync.ConfigError, match=match):
        ip_sync.load_config()


def test_build_client_uses_digest_keys(configured_env):
    client = ip_sync.build_client(ip_sync.load_config())
    try:
        assert client.auth_mode == "digest"
    finally:
        client.close()


# --------------------------------------------------------------------------- #
# Public IP lookup
# --------------------------------------------------------------------------- #


def _ip_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_fetch_public_ip_uses_first_working_service():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "down.example":
            return httpx.Response(503)
        return httpx.Response(200, text="203.0.113.9\n")

    with _ip_client(handler) as client:
        ip = ip_sync.fetch_public_ip(
            client, ["https://down.example", "https://up.example"], timeout=5
        )

    assert ip == "203.0.113.9"


def test_fetch_public_ip_skips_html_and_private_addresses():
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "captive.example":
            return httpx.Response(200, text="<html>login required</html>")
        if host == "local.example":
            return httpx.Response(200, text="127.0.0.1")
        return httpx.Response(200, text="198.51.100.4")

    with _ip_client(handler) as client:
        ip = ip_sync.fetch_public_ip(
            client,
            ["https://captive.example", "https://local.example", "https://good.example"],
            timeout=5,
        )

    assert ip == "198.51.100.4"


def test_fetch_public_ip_reports_every_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="nope")

    with _ip_client(handler) as client, pytest.raises(
        ip_sync.IpLookupError, match="all public IP lookups failed"
    ):
        ip_sync.fetch_public_ip(client, ["https://a.example"], timeout=5)


def test_fetch_public_ip_normalizes_ipv6():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="2001:0db8:0000:0000:0000:0000:0000:0001")

    with _ip_client(handler) as client:
        ip = ip_sync.fetch_public_ip(client, ["https://v6.example"], timeout=5)

    assert ip == "2001:db8::1"


# --------------------------------------------------------------------------- #
# Access list reconciliation
# --------------------------------------------------------------------------- #


def test_reconcile_adds_missing_entry():
    access_list = FakeAccessList()

    result = ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert result.changed
    assert result.added
    assert access_list.created == [
        [{"ipAddress": "203.0.113.9", "comment": COMMENT}]
    ]
    assert access_list.deleted == []


def test_reconcile_is_idempotent():
    access_list = FakeAccessList([fake_entry("203.0.113.9", comment=COMMENT)])

    result = ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert not result.changed
    assert access_list.created == []
    assert access_list.deleted == []


def test_reconcile_replaces_stale_managed_entry():
    access_list = FakeAccessList([fake_entry("198.51.100.7", comment=COMMENT)])

    result = ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert result.added is True
    assert result.removed == ("198.51.100.7",)
    assert access_list.created[0][0]["ipAddress"] == "203.0.113.9"
    assert access_list.deleted == ["198.51.100.7"]
    assert [entry.ip_address for entry in access_list.entries] == ["203.0.113.9"]


def test_reconcile_never_touches_entries_without_the_comment():
    access_list = FakeAccessList(
        [
            fake_entry("198.51.100.7", comment="office"),
            fake_entry("10.0.0.0/8", comment="vpc"),
        ]
    )

    result = ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert result.added
    assert access_list.deleted == []
    assert len(access_list.entries) == 3


def test_reconcile_does_not_duplicate_existing_ip_with_other_comment():
    access_list = FakeAccessList([fake_entry("203.0.113.9", comment="manual")])

    result = ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert not result.changed
    assert access_list.created == []
    assert access_list.deleted == []


def test_reconcile_dry_run_only_reports():
    access_list = FakeAccessList([fake_entry("198.51.100.7", comment=COMMENT)])

    result = ip_sync.reconcile(
        access_list, PROJECT_ID, "203.0.113.9", COMMENT, dry_run=True
    )

    assert result.added
    assert result.removed == ("198.51.100.7",)
    assert access_list.created == []
    assert access_list.deleted == []
    assert [entry.ip_address for entry in access_list.entries] == ["198.51.100.7"]


def test_reconcile_matches_equivalent_ipv6_spelling():
    access_list = FakeAccessList([fake_entry("2001:db8::1", comment=COMMENT)])

    result = ip_sync.reconcile(access_list, PROJECT_ID, "2001:0db8:0:0:0:0:0:1", COMMENT)

    assert not result.changed
    assert access_list.deleted == []


def test_reconcile_reads_all_pages(monkeypatch):
    monkeypatch.setattr(ip_sync, "PAGE_SIZE", 2)
    access_list = FakeAccessList(
        [
            fake_entry("198.51.100.7", comment=COMMENT),
            fake_entry("198.51.100.8", comment="office"),
            fake_entry("198.51.100.9", comment=COMMENT),
        ],
        page_size=2,
    )

    result = ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert access_list.list_calls == [1, 2]
    assert result.removed == ("198.51.100.7", "198.51.100.9")
    assert access_list.deleted == ["198.51.100.7", "198.51.100.9"]


class FlakyAccessList(FakeAccessList):
    def __init__(self, failures: int, status_code: int = 503) -> None:
        super().__init__()
        self.failures = failures
        self.status_code = status_code
        self.attempts = 0

    def create_group_access_list_entry(self, group_id, body, **kwargs):
        self.attempts += 1
        if self.attempts <= self.failures:
            raise ip_sync.AtlasApiError(self.status_code, "flaky")
        return super().create_group_access_list_entry(group_id, body, **kwargs)


def test_reconcile_retries_transient_failures(monkeypatch):
    monkeypatch.setattr(ip_sync.time, "sleep", lambda _seconds: None)
    access_list = FlakyAccessList(failures=2)

    result = ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert result.added
    assert access_list.attempts == 3


def test_reconcile_does_not_retry_client_errors(monkeypatch):
    monkeypatch.setattr(ip_sync.time, "sleep", lambda _seconds: None)
    access_list = FlakyAccessList(failures=1, status_code=403)

    with pytest.raises(ip_sync.AtlasApiError):
        ip_sync.reconcile(access_list, PROJECT_ID, "203.0.113.9", COMMENT)

    assert access_list.attempts == 1


# --------------------------------------------------------------------------- #
# Main loop wiring
# --------------------------------------------------------------------------- #


class FakeAtlas:
    def __init__(self, access_list: FakeAccessList) -> None:
        self.project_ip_access_list = access_list

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def test_run_once_checks_ip_and_updates_access_list(
    configured_env, monkeypatch, tmp_path
):
    access_list = FakeAccessList([fake_entry("198.51.100.7", comment=COMMENT)])
    monkeypatch.setattr(ip_sync, "build_client", lambda _config: FakeAtlas(access_list))
    monkeypatch.setattr(
        ip_sync, "fetch_public_ip", lambda *_args, **_kwargs: "203.0.113.9"
    )
    config = ip_sync.load_config()

    exit_code = ip_sync.run(config, once=True)

    assert exit_code == 0
    assert access_list.deleted == ["198.51.100.7"]
    assert (tmp_path / "heartbeat").exists()


def test_run_once_returns_error_when_lookup_fails(configured_env, monkeypatch, tmp_path):
    access_list = FakeAccessList()
    monkeypatch.setattr(ip_sync, "build_client", lambda _config: FakeAtlas(access_list))

    def fail(*_args, **_kwargs):
        raise ip_sync.IpLookupError("offline")

    monkeypatch.setattr(ip_sync, "fetch_public_ip", fail)
    config = ip_sync.load_config()

    assert ip_sync.run(config, once=True) == 1
    assert not (tmp_path / "heartbeat").exists()


def test_main_without_credentials_returns_config_error(monkeypatch, tmp_path):
    monkeypatch.setenv("ENV_FILE", str(tmp_path / "missing.env"))

    assert ip_sync.main([]) == 2


def test_healthcheck_accepts_fresh_heartbeat(monkeypatch, tmp_path, capsys):
    heartbeat = tmp_path / "heartbeat"
    heartbeat.write_text("0", encoding="utf-8")
    monkeypatch.setenv("HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setenv("CHECK_INTERVAL_SECONDS", "60")

    assert healthcheck.main() == 0
    assert "healthy" in capsys.readouterr().out


def test_healthcheck_rejects_stale_heartbeat(monkeypatch, tmp_path):
    heartbeat = tmp_path / "heartbeat"
    heartbeat.write_text("0", encoding="utf-8")
    old = time.time() - 10_000
    os.utime(heartbeat, (old, old))
    monkeypatch.setenv("HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setenv("CHECK_INTERVAL_SECONDS", "60")

    assert healthcheck.main() == 1


def test_healthcheck_rejects_missing_heartbeat(monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTBEAT_FILE", str(tmp_path / "missing"))

    assert healthcheck.main() == 1


def test_entry_address_handles_cidr_and_security_group():
    assert ip_sync.entry_address(fake_entry(cidr_block="10.0.0.0/8")) == "10.0.0.0/8"
    assert ip_sync.entry_address(fake_entry(aws_security_group="sg-1234")) == "sg-1234"
    assert ip_sync.entry_address(fake_entry()) is None


def test_write_heartbeat_creates_missing_directory(tmp_path):
    ip_sync.write_heartbeat(str(tmp_path / "missing-dir" / "heartbeat"))

    assert Path(tmp_path / "missing-dir" / "heartbeat").exists()
