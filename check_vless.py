#!/usr/bin/env python3
"""Check HTTP/TLS, WebSocket Upgrade and optional VLESS TCP forwarding (stdlib only)."""

import argparse
import asyncio
import base64
import hashlib
import os
import socket
import ssl
import struct
import sys
import uuid
from contextlib import suppress
from urllib.parse import urlsplit

GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


async def read_response(reader):
    raw = await reader.readuntil(b'\r\n\r\n')
    lines = raw.decode('iso-8859-1').split('\r\n')
    headers = {}
    for line in lines[1:]:
        if ':' in line:
            name, value = line.split(':', 1)
            headers[name.lower()] = value.strip()
    return lines[0], headers


async def send_frame(writer, opcode, data):
    mask = os.urandom(4)
    length = len(data)
    if length < 126:
        header = bytes([0x80 | opcode, 0x80 | length])
    elif length <= 65535:
        header = struct.pack('!BBH', 0x80 | opcode, 0xFE, length)
    else:
        header = struct.pack('!BBQ', 0x80 | opcode, 0xFF, length)
    writer.write(header + mask + bytes(v ^ mask[i & 3] for i, v in enumerate(data)))
    await writer.drain()


async def read_message(reader, writer):
    chunks = []
    total = 0
    while True:
        first, second = await reader.readexactly(2)
        if first & 0x70 or second & 0x80:
            raise RuntimeError('invalid WebSocket server frame')
        length = second & 0x7f
        if length == 126:
            length = struct.unpack('!H', await reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack('!Q', await reader.readexactly(8))[0]
        total += length
        if total > 4 * 1024 * 1024:
            raise RuntimeError('WebSocket response exceeds 4 MiB')
        payload = await reader.readexactly(length)
        opcode = first & 0x0f
        if opcode == 8:
            code = struct.unpack('!H', payload[:2])[0] if len(payload) >= 2 else None
            reason = payload[2:].decode('utf-8', 'replace')
            raise RuntimeError(f'WebSocket closed: code={code} reason={reason!r}')
        if opcode == 9:
            await send_frame(writer, 10, payload)
            continue
        if opcode == 10:
            return opcode, payload
        if opcode not in (0, 2):
            raise RuntimeError(f'unexpected WebSocket opcode: {opcode}')
        chunks.append(payload)
        if first & 0x80:
            return 2, b''.join(chunks)


async def diagnose(args):
    parsed = urlsplit(args.url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError('--url must be an http:// or https:// origin')
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
        raise ValueError('--url must contain only scheme, host and optional port; set --path separately')
    if not args.path.startswith('/') or '\r' in args.path or '\n' in args.path:
        raise ValueError('--path must start with / and contain no line breaks')
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    host_header = parsed.netloc
    context = ssl.create_default_context() if parsed.scheme == 'https' else None
    family = { 'auto': socket.AF_UNSPEC, '4': socket.AF_INET, '6': socket.AF_INET6 }[args.family]

    async def connect():
        return await asyncio.wait_for(
            asyncio.open_connection(
                host, port, ssl=context, family=family,
                happy_eyeballs_delay=0.25, interleave=1,
                server_hostname=host if context else None,
            ), args.timeout,
        )

    async def close(writer):
        writer.close()
        with suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), 2)

    print(f'Endpoint: {args.url}  WebSocket path: {args.path}', flush=True)
    stage = 'HTTP/TLS /time'
    try:
        reader, writer = await connect()
        try:
            tls = writer.get_extra_info('ssl_object')
            print(f'Connected: {writer.get_extra_info("peername")} TLS={tls.version() if tls else "off"}', flush=True)
            writer.write(f'GET /time HTTP/1.1\r\nHost: {host_header}\r\nConnection: close\r\n\r\n'.encode('ascii'))
            await writer.drain()
            status, headers = await asyncio.wait_for(read_response(reader), args.timeout)
            if status.split()[1] != '200':
                raise RuntimeError(status)
            print(f'PASS /time: {status}', flush=True)
        finally:
            await close(writer)

        stage = 'WebSocket Upgrade'
        reader, writer = await connect()
        try:
            key = base64.b64encode(os.urandom(16)).decode('ascii')
            request = (
                f'GET {args.path} HTTP/1.1\r\nHost: {host_header}\r\n'
                'Connection: Upgrade\r\nUpgrade: websocket\r\n'
                f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n'
            )
            writer.write(request.encode('ascii'))
            await writer.drain()
            status, headers = await asyncio.wait_for(read_response(reader), args.timeout)
            if status.split()[1] != '101':
                raise RuntimeError(f'{status}; 404=check path, 400/426=check Upgrade forwarding, 502=check upstream')
            expected = base64.b64encode(hashlib.sha1((key + GUID).encode('ascii')).digest()).decode('ascii')
            if headers.get('sec-websocket-accept') != expected:
                raise RuntimeError('invalid Sec-WebSocket-Accept')
            if headers.get('upgrade', '').lower() != 'websocket' or 'upgrade' not in [v.strip().lower() for v in headers.get('connection', '').split(',')]:
                raise RuntimeError('missing WebSocket Upgrade response headers')
            print(f'PASS WebSocket: {status}', flush=True)

            stage = 'WebSocket bidirectional ping/pong'
            ping = os.urandom(8)
            await send_frame(writer, 9, ping)
            opcode, payload = await asyncio.wait_for(read_message(reader, writer), args.timeout)
            if opcode != 10 or payload != ping:
                raise RuntimeError('did not receive matching pong')
            print('PASS WebSocket bidirectional ping/pong', flush=True)
            if not args.uuid:
                print('SKIP VLESS forwarding: supply --uuid matching VLESS_UUID to test authentication and egress', flush=True)
                return 0

            stage = 'VLESS authentication and TCP egress'
            user = uuid.UUID(args.uuid)
            target = args.target_host.encode('idna')
            if not 1 <= len(target) <= 255 or b'\r' in target or b'\n' in target or not 1 <= args.target_port <= 65535:
                raise ValueError('invalid HTTP test target')
            packet = b'\0' + user.bytes + b'\0\1' + struct.pack('!H', args.target_port) + b'\2' + bytes([len(target)]) + target
            http = b'GET / HTTP/1.1\r\nHost: ' + target + b'\r\nConnection: close\r\n\r\n'
            await send_frame(writer, 2, packet + http)
            response = bytearray()
            header_size = None
            while True:
                opcode, payload = await asyncio.wait_for(read_message(reader, writer), args.timeout)
                if opcode != 2:
                    continue
                response.extend(payload)
                if len(response) > 65536:
                    raise RuntimeError('target HTTP response headers exceed 64 KiB')
                if header_size is None and len(response) >= 2:
                    if response[0] != 0:
                        raise RuntimeError('invalid VLESS response version')
                    header_size = 2 + response[1]
                if header_size is not None and b'\r\n' in response[header_size:]:
                    line = bytes(response[header_size:]).split(b'\r\n', 1)[0]
                    if not line.startswith(b'HTTP/'):
                        raise RuntimeError(f'unexpected target response: {line[:200]!r}')
                    print(f'PASS VLESS -> {args.target_host}:{args.target_port}: {line.decode("iso-8859-1")}', flush=True)
                    return 0
        finally:
            await close(writer)
    except Exception as exc:
        print(f'FAIL [{stage}]: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='public origin, e.g. https://your-app.cloady.io')
    parser.add_argument('--path', default='/vless', help='WebSocket path (default /vless)')
    parser.add_argument('--uuid', help='VLESS_UUID; enables a real HTTP request through the tunnel')
    parser.add_argument('--target-host', default='example.com', help='plain HTTP test target (default example.com)')
    parser.add_argument('--target-port', type=int, default=80)
    parser.add_argument('--family', choices=('auto', '4', '6'), default='auto')
    parser.add_argument('--timeout', type=float, default=15)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error('--timeout must be positive')
    try:
        return asyncio.run(diagnose(args))
    except (ValueError, KeyboardInterrupt) as exc:
        print(f'FAIL: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
