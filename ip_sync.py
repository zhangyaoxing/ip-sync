#!/usr/bin/env python3
"""Keep a MongoDB Atlas project's IP access list in sync with this machine's public IP.

The process checks the public IP every CHECK_INTERVAL_SECONDS. Every cycle it
reconciles the project's IP access list so that exactly one entry exists for the
current IP, tagged with ACCESS_LIST_COMMENT. Entries without that comment are
never modified. The operation is idempotent: restarts, manual edits in the Atlas
UI and temporary API failures are all repaired on the next cycle.

All configuration comes from environment variables (see .env.example).
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

import httpx
from dotenv import load_dotenv
from pyatlassdk import AtlasAdminClient
from pyatlassdk.admin import AtlasApiError
from pyatlassdk.admin.models.network_permission_entry import NetworkPermissionEntry

__version__ = "1.0.0"

LOG = logging.getLogger("ip-sync")
USER_AGENT = f"ip-sync/{__version__}"

DEFAULT_INTERVAL_SECONDS = 300.0
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_COMMENT = "ip-sync"
DEFAULT_HEARTBEAT_FILE = "/tmp/ip-sync.heartbeat"
DEFAULT_LOOKUP_URLS = (
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://ifconfig.me/ip",
)

PROJECT_ID_RE = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)
LOG_LEVELS = frozenset({"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"})
MAX_COMMENT_LENGTH = 80
PAGE_SIZE = 500
MAX_PAGES = 20
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

T = TypeVar("T")


class ConfigError(RuntimeError):
    """Raised when the environment is not usable."""


class IpLookupError(RuntimeError):
    """Raised when no lookup service could return a public IP."""


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Config:
    group_id: str
    public_key: str | None
    private_key: str | None
    client_id: str | None
    client_secret: str | None
    interval_seconds: float
    comment: str
    lookup_urls: tuple[str, ...]
    timeout_seconds: float
    dry_run: bool
    heartbeat_file: str
    log_level: str


def _env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value or default


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


def load_config() -> Config:
    """Read configuration from the environment, loading ``.env`` when present."""
    load_dotenv(dotenv_path=os.getenv("ENV_FILE", ".env"))

    group_id = _env("MONGO_ATLAS_GROUP_ID")
    public_key = _env("MONGO_ATLAS_PUBLIC_KEY")
    private_key = _env("MONGO_ATLAS_PRIVATE_KEY")
    client_id = _env("MONGO_ATLAS_CLIENT_ID")
    client_secret = _env("MONGO_ATLAS_CLIENT_SECRET")

    has_api_key = bool(public_key and private_key)
    has_service_account = bool(client_id and client_secret)

    if (public_key or private_key) and not has_api_key:
        raise ConfigError("set both MONGO_ATLAS_PUBLIC_KEY and MONGO_ATLAS_PRIVATE_KEY")
    if (client_id or client_secret) and not has_service_account:
        raise ConfigError("set both MONGO_ATLAS_CLIENT_ID and MONGO_ATLAS_CLIENT_SECRET")
    if has_api_key and has_service_account:
        raise ConfigError(
            "configure either Atlas API keys or OAuth service account credentials, not both"
        )
    if not has_api_key and not has_service_account:
        raise ConfigError(
            "missing Atlas credentials: set MONGO_ATLAS_PUBLIC_KEY and "
            "MONGO_ATLAS_PRIVATE_KEY (or MONGO_ATLAS_CLIENT_ID and "
            "MONGO_ATLAS_CLIENT_SECRET for a service account)"
        )
    if not group_id:
        raise ConfigError(
            "missing MONGO_ATLAS_GROUP_ID (the 24-character Atlas project id, "
            "see Project Settings in the Atlas UI)"
        )
    if not PROJECT_ID_RE.match(group_id):
        raise ConfigError(
            f"MONGO_ATLAS_GROUP_ID must be a 24-character hex project id, got {group_id!r}"
        )

    interval = _env_float("CHECK_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS)
    if interval <= 0:
        raise ConfigError(f"CHECK_INTERVAL_SECONDS must be greater than 0, got {interval}")

    timeout = _env_float("HTTP_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    if timeout <= 0:
        raise ConfigError(f"HTTP_TIMEOUT_SECONDS must be greater than 0, got {timeout}")

    comment = _env("ACCESS_LIST_COMMENT", DEFAULT_COMMENT) or DEFAULT_COMMENT
    if len(comment) > MAX_COMMENT_LENGTH:
        raise ConfigError(
            f"ACCESS_LIST_COMMENT must be at most {MAX_COMMENT_LENGTH} characters, "
            f"got {len(comment)}"
        )

    raw_urls = _env("IP_LOOKUP_URLS")
    lookup_urls = (
        tuple(part.strip() for part in raw_urls.split(",") if part.strip())
        if raw_urls
        else DEFAULT_LOOKUP_URLS
    )
    if not lookup_urls:
        raise ConfigError("IP_LOOKUP_URLS must contain at least one URL")
    for url in lookup_urls:
        if not url.lower().startswith(("http://", "https://")):
            raise ConfigError(f"IP_LOOKUP_URLS entry must be an http(s) URL, got {url!r}")

    log_level = (_env("LOG_LEVEL", "INFO") or "INFO").upper()
    if log_level not in LOG_LEVELS:
        raise ConfigError(f"LOG_LEVEL is not a valid logging level: {log_level!r}")

    return Config(
        group_id=group_id,
        public_key=public_key,
        private_key=private_key,
        client_id=client_id,
        client_secret=client_secret,
        interval_seconds=interval,
        comment=comment,
        lookup_urls=lookup_urls,
        timeout_seconds=timeout,
        dry_run=_env_bool("DRY_RUN", False),
        heartbeat_file=_env("HEARTBEAT_FILE", DEFAULT_HEARTBEAT_FILE)
        or DEFAULT_HEARTBEAT_FILE,
        log_level=log_level,
    )


def build_client(config: Config) -> AtlasAdminClient:
    """Create the Atlas client, reusing the SDK's MONGO_ATLAS_BASE_URL override."""
    timeout = max(config.timeout_seconds, DEFAULT_TIMEOUT_SECONDS)
    if config.public_key and config.private_key:
        return AtlasAdminClient(
            public_key=config.public_key,
            private_key=config.private_key,
            timeout=timeout,
        )
    return AtlasAdminClient(
        client_id=config.client_id,
        client_secret=config.client_secret,
        timeout=timeout,
    )


# --------------------------------------------------------------------------- #
# Public IP lookup
# --------------------------------------------------------------------------- #


def fetch_public_ip(
    client: httpx.Client, urls: Sequence[str], timeout: float
) -> str:
    """Return the first valid IP answered by one of ``urls``.

    Lookup services are tried in order so that one outage or one captive-portal
    style HTML response does not stop the sync.
    """
    errors: list[str] = []
    headers = {"User-Agent": USER_AGENT, "Accept": "text/plain"}
    for url in urls:
        try:
            response = client.get(url, timeout=timeout, headers=headers)
            response.raise_for_status()
            address = ipaddress.ip_address(response.text.strip())
        except (httpx.HTTPError, ValueError) as exc:
            errors.append(f"{url}: {exc}")
            LOG.warning("public IP lookup via %s failed: %s", url, exc)
            continue
        if address.is_loopback or address.is_unspecified:
            errors.append(f"{url}: refused non-public address {address}")
            LOG.warning("lookup via %s returned non-public address %s", url, address)
            continue
        if not address.is_global:
            LOG.warning("public IP %s reported by %s is not globally routable", address, url)
        return str(address)
    raise IpLookupError("all public IP lookups failed: " + "; ".join(errors))


# --------------------------------------------------------------------------- #
# Access list reconciliation
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SyncResult:
    ip: str
    added: bool = False
    removed: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return self.added or bool(self.removed)


def entry_address(entry: object) -> str | None:
    """Return the address-like value of an access list entry, if any."""
    for attribute in ("ip_address", "cidr_block", "aws_security_group"):
        value = getattr(entry, attribute, None)
        if value:
            return str(value)
    return None


def normalize_address(value: str) -> str:
    """Normalize IP formatting (for example IPv6 zero compression) for comparison."""
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return value.strip()


def _with_retry(
    call: Callable[[], T],
    *,
    what: str,
    attempts: int = 3,
    base_delay: float = 1.5,
) -> T:
    """Run an Atlas API call, retrying rate limits, 5xx responses and network errors."""
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except AtlasApiError as exc:
            if exc.status_code not in RETRYABLE_STATUS or attempt == attempts:
                raise
            delay = base_delay * 2 ** (attempt - 1)
            LOG.warning(
                "%s failed with HTTP %s, retrying in %.1fs", what, exc.status_code, delay
            )
        except httpx.TransportError as exc:
            if attempt == attempts:
                raise
            delay = base_delay * 2 ** (attempt - 1)
            LOG.warning("%s failed (%s), retrying in %.1fs", what, exc, delay)
        time.sleep(delay)
    raise AssertionError("retry loop exited unexpectedly")  # pragma: no cover


def list_access_list_entries(access_list: object, group_id: str) -> list:
    """Return all project access list entries, following API pagination."""
    entries: list = []
    page = 1
    while page <= MAX_PAGES:
        response = _with_retry(
            lambda page=page: access_list.list_group_access_list_entries(
                group_id,
                include_count=False,
                items_per_page=PAGE_SIZE,
                page_num=page,
            ),
            what=f"listing access list entries (page {page})",
        )
        batch = list(getattr(response, "results", None) or [])
        entries.extend(batch)
        if len(batch) < PAGE_SIZE:
            return entries
        page += 1
    LOG.warning(
        "access list has more than %d entries; only the first %d were inspected",
        PAGE_SIZE * MAX_PAGES,
        len(entries),
    )
    return entries


def reconcile(
    access_list: object,
    group_id: str,
    ip: str,
    comment: str,
    *,
    dry_run: bool = False,
) -> SyncResult:
    """Make ``ip`` the only access list entry tagged with ``comment``.

    Entries without the configured comment are never modified. The new entry is
    added before stale ones are removed so the project is never left without an
    entry for the current address.
    """
    target = normalize_address(ip)
    entries = list_access_list_entries(access_list, group_id)

    managed = [entry for entry in entries if (getattr(entry, "comment", None) or "").strip() == comment]
    present = {
        normalize_address(address)
        for address in (entry_address(entry) for entry in entries)
        if address
    }

    added = False
    if target in present:
        LOG.debug("access list already contains %s", target)
    elif dry_run:
        LOG.info("[dry-run] would add access list entry %s (comment=%r)", target, comment)
        added = True
    else:
        body = [NetworkPermissionEntry(ip_address=target, comment=comment)]
        _with_retry(
            lambda: access_list.create_group_access_list_entry(group_id, body),
            what=f"adding access list entry {target}",
        )
        LOG.info("added access list entry %s (comment=%r)", target, comment)
        added = True

    stale: list[str] = []
    for entry in managed:
        address = entry_address(entry)
        if address and normalize_address(address) != target and address not in stale:
            stale.append(address)

    for address in stale:
        if dry_run:
            LOG.info("[dry-run] would remove stale access list entry %s", address)
            continue
        _with_retry(
            lambda address=address: access_list.delete_group_access_list_entry(
                address, group_id
            ),
            what=f"removing access list entry {address}",
        )
        LOG.info("removed stale access list entry %s", address)

    if not added and not stale:
        LOG.debug("access list already up to date")
    return SyncResult(ip=target, added=added, removed=tuple(stale))


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #


def write_heartbeat(path: str) -> None:
    """Record that a cycle finished, for the container healthcheck."""
    directory = os.path.dirname(path)
    try:
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"{time.time():.0f}\n")
    except OSError as exc:
        LOG.warning("cannot write heartbeat file %s: %s", path, exc)


def install_signal_handlers(stop: threading.Event) -> None:
    def handle(signum: int, _frame: object) -> None:
        LOG.info("received %s, shutting down after the current cycle", signal.Signals(signum).name)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, handle)
        except (ValueError, OSError):  # pragma: no cover - not the main thread
            LOG.debug("cannot install handler for %s", sig)


def run(config: Config, *, stop: threading.Event | None = None, once: bool = False) -> int:
    stop = stop or threading.Event()
    if not once:
        install_signal_handlers(stop)

    LOG.info(
        "ip-sync %s starting: project=%s interval=%.0fs comment=%r dry_run=%s",
        __version__,
        config.group_id,
        config.interval_seconds,
        config.comment,
        config.dry_run,
    )

    previous_ip: str | None = None
    with httpx.Client(follow_redirects=True) as ip_http, build_client(config) as atlas:
        while not stop.is_set():
            started = time.monotonic()
            cycle_ok = True
            try:
                ip = fetch_public_ip(ip_http, config.lookup_urls, config.timeout_seconds)
                if previous_ip is None:
                    LOG.info("current public IP: %s", ip)
                elif ip != previous_ip:
                    LOG.info("public IP changed: %s -> %s", previous_ip, ip)
                else:
                    LOG.info("current public IP: %s (unchanged)", ip)

                result = reconcile(
                    atlas.project_ip_access_list,
                    config.group_id,
                    ip,
                    config.comment,
                    dry_run=config.dry_run,
                )
                if not result.changed:
                    LOG.debug("access list already contains %s", ip)
                previous_ip = ip
                write_heartbeat(config.heartbeat_file)
            except (AtlasApiError, IpLookupError, httpx.HTTPError, OSError) as exc:
                cycle_ok = False
                LOG.error("sync cycle failed: %s", exc)
            except Exception:  # pragma: no cover - defensive
                cycle_ok = False
                LOG.exception("sync cycle failed unexpectedly")

            if once:
                return 0 if cycle_ok else 1

            elapsed = time.monotonic() - started
            stop.wait(max(0.0, config.interval_seconds - elapsed))

    LOG.info("stopped")
    return 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def configure_logging(level: str) -> None:
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(
        level=getattr(logging, level),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
        force=True,
    )
    # httpx logs every request at INFO, which would double every line we print.
    if getattr(logging, level) > logging.DEBUG:
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync a MongoDB Atlas project IP access list with the machine's public IP."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run a single check and exit (useful for cron or a manual sync)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    try:
        config = load_config()
    except ConfigError as exc:
        configure_logging("INFO")
        LOG.error("configuration error: %s", exc)
        return 2

    configure_logging(config.log_level)
    if config.interval_seconds < 60 and not args.once:
        LOG.warning(
            "CHECK_INTERVAL_SECONDS=%.0f is very short; each cycle calls the Atlas API",
            config.interval_seconds,
        )

    try:
        return run(config, once=args.once)
    except KeyboardInterrupt:  # pragma: no cover - interactive use
        LOG.info("interrupted")
        return 0


if __name__ == "__main__":
    sys.exit(main())
