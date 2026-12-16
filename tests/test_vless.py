"""Protocol regressions and platform-style HTTPS -> HTTP WebSocket integration."""

import argparse
import asyncio
import base64
import contextlib
import io
import shutil
import ssl
import struct
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import check_vless
import vs


class VlessIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.user = uuid.uuid4()
        self.connections = set()
        self.writers = []
        self.config = vs.ServerConfig(
            '127.0.0.1', 0, self.user, '/vless', 2, 2,
            65536, 4194304, 65536, 60, 128, None,
        )

        async def tracked_client(reader, writer):
            task = asyncio.current_task()
            self.connections.add(task)
            try:
                await vs.handle_client(reader, writer, self.config)
            finally:
                self.connections.discard(task)

        async def target(reader, writer):
            try:
                await reader.readuntil(b'\r\n\r\n')
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        self.server = await asyncio.start_server(tracked_client, '127.0.0.1', 0)
        self.target = await asyncio.start_server(target, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.target_port = self.target.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        for writer in self.writers:
            writer.close()
        for writer in self.writers:
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        self.server.close()
        self.target.close()
        await self.server.wait_closed()
        await self.target.wait_closed()
        pending = list(self.connections)
        if pending:
            _, remaining = await asyncio.wait(pending, timeout=1)
            for task in remaining:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def packet(self, user=None):
        return (
            b'\0' + (user or self.user).bytes + b'\0\1'
            + struct.pack('!H', self.target_port) + b'\1\x7f\0\0\1'
            + b'GET / HTTP/1.1\r\nHost: localhost\r\n\r\n'
        )

    async def upgrade(self, early=b'', path='/vless'):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        self.writers.append(writer)
        protocol = ''
        if early:
            token = base64.urlsafe_b64encode(early).rstrip(b'=').decode()
            protocol = f'Sec-WebSocket-Protocol: {token}\r\n'
        writer.write((
            f'GET {path} HTTP/1.1\r\nHost: localhost\r\n'
            'Connection: Upgrade\r\nUpgrade: websocket\r\n'
            'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n'
            f'Sec-WebSocket-Version: 13\r\n{protocol}\r\n'
        ).encode())
        await writer.drain()
        status, _ = await asyncio.wait_for(check_vless.read_response(reader), 1)
        self.assertIn('101 Switching Protocols', status)
        return reader, writer

    async def expect_target_response(self, reader, writer):
        data = bytearray()
        while b'\r\n\r\nok' not in data:
            opcode, payload = await asyncio.wait_for(check_vless.read_message(reader, writer), 1)
            self.assertEqual(opcode, 2)
            data.extend(payload)
        self.assertTrue(data.startswith(b'\0\0HTTP/1.1 200 OK'), data)

    async def test_normal_vless_forwarding(self):
        reader, writer = await self.upgrade()
        await check_vless.send_frame(writer, 2, self.packet())
        await self.expect_target_response(reader, writer)

    async def test_partial_and_full_early_data(self):
        packet = self.packet()
        for split in (1, 10, 17, 18, 20, len(packet)):
            with self.subTest(split=split):
                reader, writer = await self.upgrade(packet[:split])
                if split < len(packet):
                    await check_vless.send_frame(writer, 2, packet[split:])
                await self.expect_target_response(reader, writer)
                writer.close()
                await writer.wait_closed()

    async def test_wrong_uuid_in_early_data_rejected_immediately(self):
        reader, writer = await self.upgrade(self.packet(uuid.uuid4()))
        with self.assertRaisesRegex(RuntimeError, 'code=1008.*vless error'):
            await asyncio.wait_for(check_vless.read_message(reader, writer), 1)

    async def test_no_vless_packet_times_out(self):
        self.config = vs.ServerConfig(**{**vars(self.config), 'http_timeout': 0.1})
        reader, writer = await self.upgrade()
        with self.assertRaisesRegex(RuntimeError, 'code=1008.*VLESS request timeout'):
            await asyncio.wait_for(check_vless.read_message(reader, writer), 1)

    async def test_http_time_succeeds_but_plain_vless_requires_upgrade(self):
        for path, expected in (('/time', '200 OK'), ('/vless', '426 Upgrade Required')):
            reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
            self.writers.append(writer)
            writer.write(f'GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n'.encode())
            await writer.drain()
            status, _ = await asyncio.wait_for(check_vless.read_response(reader), 1)
            self.assertIn(expected, status)

    def diagnostic_args(self, scheme='http', port=None):
        return argparse.Namespace(
            url=f'{scheme}://localhost:{port or self.port}', path='/vless',
            uuid=str(self.user), target_host='127.0.0.1', target_port=self.target_port,
            family='4', timeout=2,
        )

    async def test_diagnostic_checks_actual_target_response(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = await check_vless.diagnose(self.diagnostic_args())
        self.assertEqual(result, 0)
        self.assertIn('PASS WebSocket bidirectional', output.getvalue())
        self.assertIn('PASS VLESS ->', output.getvalue())

    async def test_diagnostic_does_not_mistake_ack_for_egress_success(self):
        args = self.diagnostic_args()
        refused = await asyncio.start_server(lambda r,w: w.close(), '127.0.0.1', 0)
        args.target_port = refused.sockets[0].getsockname()[1]
        refused.close()
        await refused.wait_closed()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = await check_vless.diagnose(args)
        self.assertEqual(result, 1)
        self.assertIn('PASS WebSocket bidirectional', output.getvalue())
        self.assertIn('FAIL [VLESS authentication and TCP egress]', output.getvalue())

    @unittest.skipUnless(shutil.which('openssl'), 'openssl required to generate test-only TLS certificate')
    async def test_https_proxy_terminates_tls_and_forwards_plain_http_websocket(self):
        with tempfile.TemporaryDirectory(prefix='pyvless-tls-') as directory:
            cert = str(Path(directory) / 'cert.pem')
            key = str(Path(directory) / 'key.pem')
            subprocess.run([
                'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                '-keyout', key, '-out', cert, '-subj', '/CN=localhost',
                '-addext', 'subjectAltName=DNS:localhost',
            ], check=True, capture_output=True)
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(cert, key)
            client_context = ssl.create_default_context(cafile=cert)
            proxy_tasks = set()

            async def proxy(reader, writer):
                task = asyncio.current_task()
                proxy_tasks.add(task)
                upstream_writer = None
                pipes = []
                try:
                    upstream_reader, upstream_writer = await asyncio.open_connection('127.0.0.1', self.port)

                    async def pipe(source, destination):
                        while data := await source.read(65536):
                            destination.write(data)
                            await destination.drain()

                    pipes = [asyncio.create_task(pipe(reader, upstream_writer)), asyncio.create_task(pipe(upstream_reader, writer))]
                    await asyncio.wait(pipes, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for pending in pipes:
                        pending.cancel()
                    await asyncio.gather(*pipes, return_exceptions=True)
                    for destination in (writer, upstream_writer):
                        if destination:
                            destination.close()
                            with contextlib.suppress(Exception):
                                await destination.wait_closed()
                    proxy_tasks.discard(task)

            proxy_server = await asyncio.start_server(proxy, '127.0.0.1', 0, ssl=server_context)
            try:
                args = self.diagnostic_args('https', proxy_server.sockets[0].getsockname()[1])
                output = io.StringIO()
                with patch.object(check_vless.ssl, 'create_default_context', return_value=client_context), contextlib.redirect_stdout(output):
                    result = await check_vless.diagnose(args)
                self.assertEqual(result, 0, output.getvalue())
                self.assertIn('TLS=TLS', output.getvalue())
                self.assertIn('PASS /time', output.getvalue())
                self.assertIn('PASS VLESS ->', output.getvalue())
            finally:
                proxy_server.close()
                await proxy_server.wait_closed()
                if proxy_tasks:
                    await asyncio.wait_for(asyncio.gather(*list(proxy_tasks)), 2)

    def test_regular_subprotocols_are_ignored(self):
        self.assertEqual(vs.decode_ws_early_data('chat, graphql-ws', self.user), (b'', None))


if __name__ == '__main__':
    unittest.main()
