from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from plone.app.event import _download as _download_module
from plone.app.event.ical.importer import download_ical
from unittest import mock

import requests
import socket
import threading
import unittest

DATA = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Some feed</title>
    <link>https://example.org</link>
    <item>
      <title>Some item</title>
      <link>https://example.org/item</link>
    </item>
  </channel>
</rss>
"""


class Handler(BaseHTTPRequestHandler):
    """Serve DATA, or what the routes of the server say.

    A route is a function that gets the handler.
    """

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.hosts.append(self.headers["Host"])
        self.server.paths.append(self.path)
        route = self.server.routes.get(self.path)
        if route is not None:
            route(self)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml")
        self.send_header("Content-Length", str(len(DATA)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(DATA)

    def send_chunked(self, data, chunk_size):
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        for start in range(0, len(data), chunk_size):
            chunk = data[start : start + chunk_size]
            try:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            except OSError:
                # The client stopped reading.
                return
            self.server.sent += len(chunk)
        self.wfile.write(b"0\r\n\r\n")

    def send_redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def log_message(self, *args):
        pass


@contextmanager
def local_server():
    """Run an http server on 127.0.0.1, on a free port."""
    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.hosts = []
    server.paths = []
    server.routes = {}
    server.sent = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def fake_dns(mapping):
    """Let some host names resolve to the given IP addresses."""
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host in mapping:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in mapping[host]
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    with mock.patch.object(socket, "getaddrinfo", getaddrinfo):
        yield


class TestAddressCheck(unittest.TestCase):
    def test_is_allowed_address(self):
        check = _download_module._is_allowed_address
        for address in (
            "8.8.8.8",
            "151.101.1.69",
            "2a04:4e42::645",
        ):
            self.assertTrue(check(address), address)
        for address in (
            "127.0.0.1",
            "127.1.2.3",
            "0.0.0.0",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "224.0.0.1",
            "255.255.255.255",
            "::1",
            "::",
            "fe80::1",
            "fe80::1%eth0",
            "fc00::1",
            "fd00:ec2::254",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "not an address",
        ):
            self.assertFalse(check(address), address)

    def test_refuse_host_with_internal_address(self):
        """A host name may resolve to an internal address: refuse it."""
        with local_server() as server:
            port = server.server_address[1]
            url = f"http://some.example.org:{port}/path"
            with fake_dns({"some.example.org": ["127.0.0.1"]}):
                with self.assertRaises(requests.exceptions.ConnectionError) as cm:
                    _download_module._download(url, 1000)
            self.assertIn("non-public", str(cm.exception))
            self.assertEqual(server.hosts, [])

    def test_refuse_host_with_one_internal_address(self):
        with local_server() as server:
            port = server.server_address[1]
            url = f"http://some.example.org:{port}/path"
            with fake_dns({"some.example.org": ["8.8.8.8", "127.0.0.1"]}):
                with self.assertRaises(requests.exceptions.ConnectionError):
                    _download_module._download(url, 1000)
            self.assertEqual(server.hosts, [])

    def test_connect_to_checked_address(self):
        """We connect to the address that we checked, with the original host."""
        with local_server() as server:
            port = server.server_address[1]
            url = f"http://some.example.org:{port}/path"
            with fake_dns({"some.example.org": ["127.0.0.1"]}):
                with mock.patch.object(
                    _download_module, "_is_allowed_address", return_value=True
                ):
                    contents, response = _download_module._download(url, 1000)
            self.assertEqual(contents, DATA)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(server.hosts, [f"some.example.org:{port}"])


class TestDownload(unittest.TestCase):
    """Test downloading from a local server.

    The address check refuses 127.0.0.1, so we switch it off.
    """

    def setUp(self):
        patcher = mock.patch.object(
            _download_module, "_is_allowed_address", return_value=True
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_download(self):
        with local_server() as server:
            port = server.server_address[1]
            contents, response = _download_module._download(
                f"http://127.0.0.1:{port}/path", 1000
            )
        self.assertEqual(contents, DATA)
        self.assertEqual(response.status_code, 200)

    def test_no_limit(self):
        with self.assertRaises(ValueError):
            _download_module._download("http://127.0.0.1/path", 0)

    def test_content_length_too_large(self):
        with local_server() as server:
            port = server.server_address[1]
            with self.assertRaises(ValueError):
                _download_module._download(f"http://127.0.0.1:{port}/path", 10)

    def test_not_found(self):
        def not_found(handler):
            handler.send_response(404)
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()

        with local_server() as server:
            port = server.server_address[1]
            server.routes["/path"] = not_found
            with self.assertRaises(requests.exceptions.HTTPError):
                _download_module._download(f"http://127.0.0.1:{port}/path", 1000)

    def test_chunked(self):
        """Read all chunks, not only the last one."""
        data = DATA * 30
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/path"] = lambda handler: handler.send_chunked(data, 1024)
            contents, response = _download_module._download(
                f"http://127.0.0.1:{port}/path", len(data)
            )
        self.assertEqual(contents, data)
        self.assertEqual(response.status_code, 200)

    def test_chunked_too_large(self):
        """The size limit holds for chunked responses."""
        chunk_size = 1024
        data = b"x" * chunk_size * 4000

        def send(handler):
            # Use a small send buffer.  Otherwise the server may write all
            # data into the socket buffers before the client has even started
            # reading.  On Linux these buffers can grow to several megabytes.
            handler.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * chunk_size
            )
            handler.send_chunked(data, chunk_size)

        with local_server() as server:
            port = server.server_address[1]
            server.routes["/path"] = send
            with self.assertRaises(ValueError):
                _download_module._download(
                    f"http://127.0.0.1:{port}/path", 10 * chunk_size
                )
        # We may read a bit more than the limit, and the server may send a
        # bit more than we read, but certainly not everything.
        self.assertLess(server.sent, len(data) / 2)

    def test_redirect(self):
        """We do not follow redirects."""
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/old"] = lambda handler: handler.send_redirect("/path")
            with self.assertRaises(ValueError):
                _download_module._download(f"http://127.0.0.1:{port}/old", 1000)
        self.assertEqual(server.paths, ["/old"])


class TestDownloadIcal(unittest.TestCase):
    def test_download_ical_internal_address(self):
        with local_server() as server:
            port = server.server_address[1]
            with fake_dns({"ical.example.org": ["127.0.0.1"]}):
                with self.assertRaises(requests.exceptions.ConnectionError):
                    download_ical(f"http://ical.example.org:{port}/ical")
            self.assertEqual(server.hosts, [])

    def test_download_ical_chunked(self):
        data = DATA * 30
        with local_server() as server:
            port = server.server_address[1]
            server.routes["/ical"] = lambda handler: handler.send_chunked(data, 1024)
            with mock.patch.object(
                _download_module, "_is_allowed_address", return_value=True
            ):
                self.assertEqual(download_ical(f"http://127.0.0.1:{port}/ical"), data)
                with self.assertRaises(ValueError):
                    download_ical(f"http://127.0.0.1:{port}/ical", limit=2000)
