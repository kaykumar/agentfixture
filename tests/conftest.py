"""Shared test setup."""

import http.server
import socketserver


def _bind_without_dns(self):
    # HTTPServer.server_bind calls socket.getfqdn(), a reverse DNS lookup that can stall for 30s or more on
    # macOS CI runners. The stand-in servers in these tests only listen on 127.0.0.1, so skip it.
    socketserver.TCPServer.server_bind(self)
    self.server_name, self.server_port = "localhost", self.server_address[1]


http.server.HTTPServer.server_bind = _bind_without_dns
