"""Download a url without letting it reach internal addresses.

This is used for urls that the Plone Site itself downloads, for example
an RSS feed or an ical file.  You should first check the url with a
validator that only accepts normal http(s) urls with a domain name.
But that is not enough: the DNS of any domain can point to an internal
address.  So here we check the IP addresses at the moment we connect.

Most of this is copied from plone.app.standardtiles.
"""

from logging import getLogger
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError
from urllib3.exceptions import NameResolutionError
from urllib3.exceptions import NewConnectionError
from urllib3.util.connection import allowed_gai_family
from urllib3.util.connection import create_connection

import ipaddress
import requests
import socket
import sys


# Read the response in pieces of this size.  This is not the size limit.
_READ_CHUNK_SIZE = 65536

logger = getLogger(__name__)


def _is_allowed_address(address):
    """Is this IP address one that we may connect to?

    Only allow global addresses, so no loopback, private, link-local (which
    includes the cloud metadata service on 169.254.169.254), shared, reserved
    or multicast addresses.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        # For example an IPv6 address with a scope id, like "fe80::1%eth0".
        # Such addresses are link-local anyway.
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        # "::ffff:127.0.0.1" is 127.0.0.1.  Older Pythons do not check this.
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class ForbiddenAddressError(NewConnectionError):
    """The host resolves to an address that we do not want to connect to."""


class _GlobalOnlyConnectionMixin:
    """Mixin for urllib3 connections that only connect to global addresses.

    We check the addresses that the host name resolves to, at the moment we
    connect, and then connect to exactly the address that we checked.  So this
    costs no extra DNS lookup, and the name cannot resolve to a different
    address in between.

    TLS is not affected: the certificate is still checked against the host
    name from the url.
    """

    def _new_conn(self):
        host = self._dns_host
        if host.startswith("["):
            host = host.strip("[]")
        try:
            infos = socket.getaddrinfo(
                host, self.port, allowed_gai_family(), socket.SOCK_STREAM
            )
        except socket.gaierror as e:
            raise NameResolutionError(self.host, self, e) from e
        addresses = [info[4][0] for info in infos]
        if not addresses:
            raise NewConnectionError(self, f"Could not resolve {self.host}")
        forbidden = [
            address for address in addresses if not _is_allowed_address(address)
        ]
        if forbidden:
            # Refuse the host if any of its addresses is forbidden.
            raise ForbiddenAddressError(
                self,
                f"Refusing to connect to {self.host}: it resolves to "
                f"non-public address(es) {', '.join(forbidden)}",
            )
        err = None
        for address in addresses:
            try:
                # This is an IP address, so this does no new DNS lookup.
                sock = create_connection(
                    (address, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except socket.timeout as e:
                # On Python 3.10+ this is the same as TimeoutError.
                err = ConnectTimeoutError(
                    self,
                    f"Connection to {self.host} timed out. "
                    f"(connect timeout={self.timeout})",
                )
                err.__cause__ = e
            except OSError as e:
                err = NewConnectionError(
                    self, f"Failed to establish a new connection: {e}"
                )
                err.__cause__ = e
            else:
                sys.audit("http.client.connect", self, self.host, self.port)
                return sock
        raise err


class _GlobalOnlyHTTPConnection(_GlobalOnlyConnectionMixin, HTTPConnection):
    pass


class _GlobalOnlyHTTPSConnection(_GlobalOnlyConnectionMixin, HTTPSConnection):
    pass


class _GlobalOnlyHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _GlobalOnlyHTTPConnection


class _GlobalOnlyHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _GlobalOnlyHTTPSConnection


class _GlobalOnlyAdapter(HTTPAdapter):
    """Transport adapter for requests that only connects to global addresses.

    When a proxy is configured, for example with the HTTPS_PROXY environment
    variable, requests uses a different pool manager, and we do not check
    anything: the connection then goes to the proxy, which may well be on a
    private address.  Filtering is the job of the proxy then.
    """

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _GlobalOnlyHTTPConnectionPool,
            "https": _GlobalOnlyHTTPSConnectionPool,
        }


def _download(url, limit, headers=None):
    """Download a url, with a size limit and timeout.

    The url is trusted: you should have already validated it.
    We only connect to global IP addresses, and do not follow redirects:
    a redirect could circumvent the url validator.

    This function may raise exceptions from the requests library, or raise its
    own ValueErrors.  The caller should catch and handle this, if wanted.

    The function returns the contents, and the full response.
    Then the caller can still do something based on the response.
    """
    if limit <= 0:
        raise ValueError("You must pass a limit for the number of bytes.")
    # A connect and read timeout of slightly more than 3 seconds is recommended.
    # See https://docs.python-requests.org/en/latest/user/advanced/#timeouts
    with requests.Session() as session:
        adapter = _GlobalOnlyAdapter(max_retries=0)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        response = session.get(
            url, stream=True, allow_redirects=False, timeout=3.5, headers=headers
        )
        if response.is_redirect:
            location = response.headers.get("Location")
            response.close()
            raise ValueError(
                f"Url {url} redirects to {location}.  We do not follow "
                "redirects.  Consider using the new url."
            )
        return _read_response(response, limit)


def _read_response(response, limit):
    """Read the content of a streaming response, with a size limit."""
    response.raise_for_status()
    if response.status_code == 304:
        # not modified
        return b"", response

    # Check the content length header, if it exists.
    length = response.headers.get("Content-Length")
    if length and int(length) > limit:
        response.close()
        raise ValueError("Content-Length header too large")

    # Read the content in pieces, and stop as soon as we get more than the
    # limit: we don't want to load a multi Gigabyte file.  A piece may be
    # smaller than the requested size, for example one piece per chunk with
    # chunked transfer encoding, so we must count the total.
    content = bytearray()
    for chunk in response.iter_content(_READ_CHUNK_SIZE):
        content += chunk
        if len(content) > limit:
            response.close()
            raise ValueError("Downloaded too much content.")
    return bytes(content), response
