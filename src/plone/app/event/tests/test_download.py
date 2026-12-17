"""Tests for downloading an ical url.

The download itself is done and tested in plone.base.download.
Here we check that we use it correctly.
"""

from contextlib import contextmanager
from plone.app.event.ical import importer
from plone.app.event.ical.importer import download_ical
from unittest import mock

import requests
import socket
import unittest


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


class TestDownloadIcal(unittest.TestCase):
    def test_download_ical(self):
        response = mock.Mock(status_code=200, headers={})
        with mock.patch.object(
            importer, "download", return_value=(b"data", response)
        ) as download:
            self.assertEqual(download_ical("https://example.org/ical"), b"data")
            download.assert_called_once_with(
                "https://example.org/ical", importer.MAXIMUM_ICAL_IMPORT_SIZE_BYTES
            )
            download_ical("https://example.org/ical", limit=2000)
            download.assert_called_with("https://example.org/ical", 2000)

    def test_download_ical_refused_url(self):
        for url in (
            "file:///etc/passwd",
            "http://localhost/ical",
            "http://127.0.0.1/ical",
            "http://example.org:8080/ical",
        ):
            with self.assertRaises(ValueError, msg=url):
                download_ical(url)

    def test_download_ical_internal_address(self):
        """The url is fine, but the host resolves to an internal address."""
        with fake_dns({"ical.example.org": ["127.0.0.1"]}):
            with self.assertRaises(requests.exceptions.ConnectionError):
                download_ical("http://ical.example.org/ical")
