"""Read an optional PROXY header from trusted TCP peers before the TLS handshake."""
import asyncio
import ipaddress
import socket


_SIGNATURE = b'\r\n\r\n\x00\r\nQUIT\n'


class ProxyProtocolDecoder:
    def __init__(self, trusted_proxies=()):
        self.trusted_proxies = tuple(trusted_proxies)

    async def source(self, connection):
        address = ipaddress.ip_address(connection.getpeername()[0])
        if isinstance(address, ipaddress.IPv6Address):
            address = address.ipv4_mapped or address
        if not any(address in network for network in self.trusted_proxies):
            return None
        loop = asyncio.get_running_loop()
        available = loop.create_future()

        def peek():
            if not available.done():
                try:
                    available.set_result(connection.recv(1, socket.MSG_PEEK))
                except BlockingIOError:
                    pass
                except OSError as error:
                    available.set_exception(error)

        loop.add_reader(connection, peek)
        try:
            first = await available
        finally:
            loop.remove_reader(connection)
        if first == b'P':
            return await self._v1(connection, loop)
        if first == _SIGNATURE[:1]:
            return await self._v2(connection, loop)
        return None

    @staticmethod
    async def _read(connection, loop, count):
        data = bytearray()
        while len(data) < count:
            fragment = await loop.sock_recv(connection, count - len(data))
            if not fragment:
                raise ValueError('不完整的 PROXY protocol 头')
            data.extend(fragment)
        return bytes(data)

    async def _v1(self, connection, loop):
        line = bytearray()
        while not line.endswith(b'\r\n'):
            if len(line) >= 107:
                raise ValueError('PROXY protocol v1 头过长')
            line.extend(await self._read(connection, loop, 1))
        fields = line[:-2].decode('ascii').split(' ')
        if fields[:2] == ['PROXY', 'UNKNOWN']:
            return None
        if len(fields) != 6 or fields[0] != 'PROXY' or fields[1] not in ('TCP4', 'TCP6'):
            raise ValueError('无效的 PROXY protocol v1 头')
        parse = ipaddress.IPv4Address if fields[1] == 'TCP4' else ipaddress.IPv6Address
        if '%' in fields[2] or '%' in fields[3] or not all(field.isdecimal() for field in fields[4:]):
            raise ValueError('无效的 PROXY protocol v1 地址')
        source, _ = parse(fields[2]), parse(fields[3])
        src_port, dst_port = map(int, fields[4:])
        if not (0 <= src_port <= 65535 and 0 <= dst_port <= 65535):
            raise ValueError('无效的 PROXY protocol v1 端口')
        return str(source), src_port

    async def _v2(self, connection, loop):
        header = await self._read(connection, loop, 16)
        if header[:12] != _SIGNATURE or header[12] not in (0x20, 0x21):
            raise ValueError('无效的 PROXY protocol v2 头')
        length = int.from_bytes(header[14:16], 'big')
        payload = await self._read(connection, loop, length)
        if header[12] == 0x20 or header[13] == 0:
            return None
        ip_length = {0x11: 4, 0x21: 16}.get(header[13])
        if ip_length is None or length < 2 * ip_length + 4:
            raise ValueError('无效的 PROXY protocol v2 地址')
        start = 2 * ip_length
        return str(ipaddress.ip_address(payload[:ip_length])), int.from_bytes(payload[start:start + 2], 'big')
