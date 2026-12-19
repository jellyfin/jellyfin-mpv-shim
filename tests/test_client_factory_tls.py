"""What `ClientManager.client_factory` tells the apiclient about TLS.

A private CA is a server-side choice and needs no client certificate: the
apiclient (>=1.21.0, `configuration.tls_verify`) verifies against
`auth.tls_server_ca` whenever it is set, so the factory must set it on its own.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]

import jellyfin_mpv_shim.clients as clients  # noqa: E402


class ServerCaTest(unittest.TestCase):
    def factory(self, **settings):
        values = dict(tls_client_cert=None, tls_client_key=None,
                      tls_server_ca=None, ignore_ssl_cert=False)
        values.update(settings)
        with mock.patch.multiple(clients.settings, **values):
            return clients.ClientManager.client_factory(
                mock.Mock(device_name="d", device_id="id"))

    def test_a_ca_without_a_client_certificate_is_used(self):
        client = self.factory(tls_server_ca="/tmp/ca.pem")
        self.assertEqual("/tmp/ca.pem",
                         client.config.data.get("auth.tls_server_ca"))

    def test_with_a_client_certificate_too(self):
        client = self.factory(tls_server_ca="/tmp/ca.pem",
                              tls_client_cert="c.pem", tls_client_key="k.pem")
        self.assertEqual("/tmp/ca.pem",
                         client.config.data.get("auth.tls_server_ca"))
        self.assertEqual("c.pem", client.config.data["auth.tls_client_cert"])


if __name__ == "__main__":
    unittest.main()
