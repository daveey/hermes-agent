"""Owned loopback CP transport fixture; no production CP or database is touched."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self):
        length = int(self.headers.get('Content-Length', '0'))
        self.rfile.read(length)
        body = json.dumps({'sessions': [], 'total': 0}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer
    do_POST = _answer


if __name__ == '__main__':
    HTTPServer.allow_reuse_address = True
    server = HTTPServer(('127.0.0.1', int(sys.argv[1])), Handler)
    print(server.server_port, flush=True)
    server.serve_forever()
