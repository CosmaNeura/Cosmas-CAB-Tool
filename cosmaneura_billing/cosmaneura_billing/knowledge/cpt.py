"""CPT descriptor ingestion — for practices holding an AMA CPT license.

CPT codes are referenced throughout this engine by number with short generic
functional labels, because the official descriptors are AMA-licensed content.
A practice that licenses CPT (via the AMA Intelligent Platform / CPT
Distribution Program) receives the *CPT Standard Data File*; this module
ingests the descriptor files from that distribution so the UI and worksheet
can show official short descriptors instead of generic labels.

NOTHING in this module ships descriptor content, and descriptor files must
never be committed to the repository. The module only reads (or fetches)
files under the practice's own license, in deployments covered by it.

How descriptors are found, in order:
  1. an explicit ``path`` argument;
  2. ``$CPT_DATA_DIR`` — a directory with the extracted Standard Data File;
  3. a previously auto-fetched copy in the local cache;
  4. **auto-fetch**: when the four ``AMA_*`` credentials are present in the
     environment (AMA_TOKEN_URL, AMA_BASE_URL, AMA_CONSUMER_KEY,
     AMA_CONSUMER_SECRET), the module mints an OAuth2 client-credentials
     token, downloads the newest release from the CPT Zip API, and extracts
     it into the cache — so any environment carrying the credentials gets
     official descriptors with no manual step. Set ``CPT_AUTO_FETCH=0`` to
     disable. Failures are non-fatal (``loaded`` stays False and
     ``fetch_error`` contains a stable, non-sensitive failure code).
     A redirect from the file endpoint is followed only to an HTTPS host
     listed exactly in ``CPT_STORAGE_HOST_ALLOWLIST`` on port 443, only when
     every DNS answer for it is a global unicast address, and only up to
     ``CPT_DOWNLOAD_MAX_BYTES``.

Accepted file layouts (auto-detected): classic Standard Data File text
(fixed "CODE<ws>DESCRIPTOR" lines, SHORTU/MEDU/LONGULT style) and tab- or
comma-delimited exports with the code first and the descriptor last.
"""
from __future__ import annotations

import base64
import contextlib
import csv
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Iterable

from ..settings import Settings, SettingsError

# preferred filenames inside a Standard Data File distribution, best first
_CANDIDATES = ("SHORTU.txt", "SHORTU.TXT", "shortu.txt",
               "MEDU.txt", "MEDU.TXT", "LONGULT.txt", "LONGUF.txt")
_CODE_RE = re.compile(r"^\s*([0-9]{4}[0-9A-Z])\s+(.+?)\s*$")

# The AMA gateway's WAF rejects requests without an explicit User-Agent
# (Python-urllib's default gets 403), so every request sends one.
_UA = "cosmaneura-billing/0.1"

# Auto-fetch can fail on provider responses whose exception text contains a
# request URL, upstream payload, or credential-adjacent detail.  Keep only
# these reviewed codes on the long-lived descriptor object; raw exception
# messages must not cross into health responses or operational logs.
_FETCH_ERROR_RELEASE_UNAVAILABLE = "release_unavailable"
_FETCH_ERROR_FAILED = "auto_fetch_failed"


def _find_descriptor_file(d: Path) -> Path | None:
    for name in _CANDIDATES:
        hits = sorted(d.rglob(name))
        if hits:
            return hits[0]
    hits = sorted(d.rglob("*.txt")) + sorted(d.rglob("*.csv"))
    return hits[0] if hits else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _urlopen(req: urllib.request.Request, timeout: int):
    """One HTTP round trip that does NOT auto-follow redirects (the file
    endpoint 303s to pre-signed storage, where forwarding the Authorization
    header would be rejected — and would leak the token). Module-level seam
    so tests can fake HTTP."""
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


REDIRECT_CODES = (301, 302, 303, 307, 308)
_READ_CHUNK = 64 * 1024
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_TLD_RE = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")


class CPTDownloadRefused(Exception):
    """A CPT download or its redirect target failed validation.

    Messages are fixed strings: they never carry the URL, which may embed a
    pre-signed credential."""


def read_capped(response, limit: int) -> bytes:
    """Read at most ``limit`` bytes, refusing (without buffering the rest)
    when the declared or actual body is larger, or shorter than declared."""
    headers = getattr(response, "headers", None)
    raw_length = headers.get("Content-Length") if headers is not None else None
    declared: int | None = None
    if raw_length is not None:
        try:
            declared = int(raw_length)
        except ValueError:
            raise CPTDownloadRefused("download has an invalid Content-Length") from None
        if declared > limit:
            raise CPTDownloadRefused("download exceeds the size limit")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(min(_READ_CHUNK, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise CPTDownloadRefused("download exceeds the size limit")
        chunks.append(chunk)
    if declared is not None and total != declared:
        raise CPTDownloadRefused("download is truncated")
    return b"".join(chunks)


def _storage_target(location: str, allowlist: Iterable[str]) -> tuple[str, str]:
    """Return ``(host, request_target)`` for an acceptable redirect, else refuse.

    Only ``https://<allowlisted DNS name>[:443]/...`` passes. IP literals,
    percent-encoded or non-LDH hosts, userinfo, and other ports never do."""
    if not location or any(not 0x20 < ord(c) < 0x7F for c in location):
        raise CPTDownloadRefused("redirect target is malformed")
    parts = urllib.parse.urlsplit(location)
    if parts.scheme != "https":
        raise CPTDownloadRefused("redirect target is not https")
    if any(c in parts.netloc for c in "@%\\[]"):
        raise CPTDownloadRefused("redirect target authority is not allowed")
    try:
        port = parts.port
    except ValueError:
        raise CPTDownloadRefused("redirect target port is invalid") from None
    if port not in (None, 443):
        raise CPTDownloadRefused("redirect target port is not allowed")
    host = parts.hostname or ""
    labels = host.split(".")
    if (len(host) > 253 or len(labels) < 2
            or not all(_DNS_LABEL_RE.fullmatch(label) for label in labels)
            or not _TLD_RE.fullmatch(labels[-1])):
        raise CPTDownloadRefused("redirect target host is not a DNS name")
    if host not in {h.strip().lower() for h in allowlist}:
        raise CPTDownloadRefused("redirect target host is not allowlisted")
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return host, target


def _is_global_unicast(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (not ip.is_global or ip.is_multicast or ip.is_private or ip.is_loopback
            or ip.is_link_local or ip.is_reserved or ip.is_unspecified):
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = [ip.ipv4_mapped, ip.sixtofour]
        if ip.teredo:
            embedded.extend(ip.teredo)
        return all(e is None or _is_global_unicast(e) for e in embedded)
    return True


def _resolve_global_unicast(host: str) -> list[str]:
    """Resolve ``host`` once; refuse unless every answer is global unicast.

    The returned addresses are what gets connected to — the name is never
    looked up again, so a later answer cannot redirect the connection."""
    addresses: list[str] = []
    for family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(
            host, 443, type=socket.SOCK_STREAM):
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise CPTDownloadRefused("redirect target resolved to a non-IP address")
        try:
            ip = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        except ValueError:
            raise CPTDownloadRefused("redirect target resolved to an invalid address") from None
        if not _is_global_unicast(ip):
            raise CPTDownloadRefused("redirect target resolved to a non-global address")
        if str(ip) not in addresses:
            addresses.append(str(ip))
    if not addresses:
        raise CPTDownloadRefused("redirect target did not resolve")
    return addresses


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a pre-vetted IP, with SNI and certificate checks for ``host``."""

    def __init__(self, host: str, address: str, timeout: int):
        self._tls = ssl.create_default_context()
        super().__init__(host, 443, timeout=timeout, context=self._tls)
        self._pinned_address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned_address, self.port), self.timeout)
        try:
            self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


@contextlib.contextmanager
def _open_pinned(host: str, address: str, target: str, timeout: int):
    """One GET over a pinned connection. Module-level seam so tests can fake it."""
    conn = _PinnedHTTPSConnection(host, address, timeout)
    response = None
    try:
        conn.request("GET", target, headers={"User-Agent": _UA, "Connection": "close"})
        response = conn.getresponse()
        yield response
    finally:
        if response is not None:
            response.close()
        conn.close()


def fetch_presigned(location: str, allowlist: Iterable[str], *,
                    timeout: int, limit: int) -> bytes:
    """Follow one file-endpoint redirect to pre-signed storage.

    The URL alone authenticates, so no Authorization header is ever sent.
    Validation completes before any connection, and the connection goes to
    the vetted addresses rather than to a fresh lookup of the name."""
    host, target = _storage_target(location, allowlist)
    last_error: OSError | None = None
    for address in _resolve_global_unicast(host):
        try:
            with _open_pinned(host, address, target, timeout) as response:
                if response.status != 200:
                    raise CPTDownloadRefused("storage did not return the file")
                return read_capped(response, limit)
        except OSError as exc:
            last_error = exc
    raise last_error or CPTDownloadRefused("storage could not be reached")


class CPTDescriptors:
    def __init__(self, path: str | os.PathLike | None = None,
                 cache_dir: str | os.PathLike | None = None,
                 settings: Settings | None = None):
        self._settings = settings or Settings.from_env()
        self._desc: dict[str, str] = {}
        self._source: str | None = None
        self.fetch_error: str | None = None
        self._cache = Path(cache_dir or self._settings.cpt_cache_dir)
        resolved = self._resolve(path)
        if resolved is not None:
            self._load(resolved)

    def _resolve(self, path: str | os.PathLike | None) -> Path | None:
        if path:
            return Path(path)
        data_dir = self._settings.cpt_data_dir
        if data_dir and Path(data_dir).is_dir():
            found = _find_descriptor_file(Path(data_dir))
            if found:
                return found
        if self._cache.is_dir():
            found = _find_descriptor_file(self._cache)
            if found:
                return found
        if self._settings.cpt_auto_fetch and self._settings.ama_configured:
            return self._auto_fetch()
        return None

    # ---- auto-fetch (AMA CPT Zip API, client-credentials OAuth2) --------- #
    def _auto_fetch(self) -> Path | None:
        try:
            token = self._token()
            credentials = self._settings.ama_credentials
            if credentials is None:
                raise SettingsError("AMA CPT credentials are not configured")
            base = credentials.base_url.rstrip("/")
            releases_path = self._settings.ama_releases_path
            releases = self._get_json(base + releases_path, token)
            release = self._pick_release(releases)
            if not release:
                self.fetch_error = _FETCH_ERROR_RELEASE_UNAVAILABLE
                return None
            file_path = self._settings.ama_file_path
            blob = self._get_bytes(
                base + file_path.format(release=urllib.parse.quote(str(release))), token)
            self._cache.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                # descriptors live in the .txt data files; skip the PDF/DOCX bulk
                for m in zf.namelist():
                    if m.lower().endswith((".txt", ".csv")):
                        zf.extract(m, self._cache)
            return _find_descriptor_file(self._cache)
        except Exception:  # never break the pipeline over descriptors
            # Do not retain or log the exception. Provider/HTTP exception text
            # is untrusted and may contain sensitive response or request data.
            self.fetch_error = _FETCH_ERROR_FAILED
            return None

    def _token(self) -> str:
        credentials = self._settings.ama_credentials
        if credentials is None:
            raise SettingsError("AMA CPT credentials are not configured")
        basic = base64.b64encode(
            f"{credentials.consumer_key}:{credentials.consumer_secret}".encode()
        ).decode()
        req = urllib.request.Request(
            credentials.token_url,
            data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
            method="POST",
            headers={"Authorization": f"Basic {basic}",
                     "Content-Type": "application/x-www-form-urlencoded",
                     "User-Agent": _UA})
        with _urlopen(req, timeout=60) as r:
            payload = json.loads(r.read())
        tok = payload.get("access_token")
        if not tok:
            raise ValueError("AMA token response did not include access_token")
        return tok

    @staticmethod
    def _get_json(url: str, token: str):
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {token}", "User-Agent": _UA})
        with _urlopen(req, timeout=120) as r:
            return json.loads(r.read())

    def _get_bytes(self, url: str, token: str) -> bytes:
        limit = self._settings.cpt_download_max_bytes
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {token}", "User-Agent": _UA})
        try:
            with _urlopen(req, timeout=300) as r:
                return read_capped(r, limit)
        except urllib.error.HTTPError as e:
            if e.code not in REDIRECT_CODES:
                raise
            loc = e.headers.get("Location")
            e.close()
            if not loc:
                raise
        return fetch_presigned(loc, self._settings.cpt_storage_host_allowlist,
                               timeout=300, limit=limit)

    @staticmethod
    def _pick_release(releases) -> str | None:
        items = releases if isinstance(releases, list) else \
            (releases.get("releases") or releases.get("data") or []) \
            if isinstance(releases, dict) else []
        if not items:
            return None
        first = items[0]
        if isinstance(first, str):
            return first
        return first.get("id") or first.get("release") or first.get("name")

    # ---- parsing --------------------------------------------------------- #
    def _load(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8", errors="replace")
        first_line = text.splitlines()[0] if text.splitlines() else ""
        if "\t" in first_line or path.suffix.lower() == ".csv":
            delim = "\t" if "\t" in first_line else ","
            for row in csv.reader(io.StringIO(text), delimiter=delim):
                if len(row) >= 2 and row[0].strip():
                    self._desc[row[0].strip().upper()] = row[-1].strip()
        else:
            for line in text.splitlines():
                m = _CODE_RE.match(line)
                if m:
                    self._desc[m.group(1)] = m.group(2)
        self._source = str(path)

    # ---- lookups -------------------------------------------------------- #
    def get(self, code: str) -> str | None:
        return self._desc.get(str(code).strip().upper())

    def relabel(self, suggestions) -> int:
        """Upgrade generic labels to official descriptors in place (E/M and
        procedure codes only). Returns how many labels were upgraded."""
        if not self.loaded:
            return 0
        n = 0
        for s in suggestions:
            official = self.get(s.code)
            if official and official != s.label:
                s.label = official
                n += 1
        return n

    @property
    def loaded(self) -> bool:
        return bool(self._desc)

    @property
    def size(self) -> int:
        return len(self._desc)

    @property
    def source(self) -> str | None:
        return self._source
