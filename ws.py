"""WebSocket minimal (RFC 6455), bibliothèque standard uniquement.

Suffisant pour des messages texte JSON : poignée de main, trames texte, ping/pong, fermeture,
fragmentation. Les trames reçues d'un client doivent être masquées (obligation de la norme).
"""
import asyncio
import base64
import hashlib
import os
import struct

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 64 * 1024        # taille maximale d'un message reçu
OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class ProtocolError(Exception):
    pass


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()


def apply_mask(data: bytes, key: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return data
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def encode_frame(opcode: int, payload: bytes, mask_key: bytes = None) -> bytes:
    n = len(payload)
    m = 0x80 if mask_key else 0
    if n < 126:
        header = bytes([0x80 | opcode, m | n])
    elif n < 65536:
        header = bytes([0x80 | opcode, m | 126]) + struct.pack(">H", n)
    else:
        header = bytes([0x80 | opcode, m | 127]) + struct.pack(">Q", n)
    if mask_key:
        return header + mask_key + apply_mask(payload, mask_key)
    return header + payload


async def read_frame(reader, require_mask=True):
    """Lit une trame. Retourne (fin, opcode, charge_utile)."""
    b1, b2 = await reader.readexactly(2)
    fin = bool(b1 & 0x80)
    if b1 & 0x70:
        raise ProtocolError("bits réservés utilisés")
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack(">H", await reader.readexactly(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", await reader.readexactly(8))[0]
    if require_mask and not masked:
        raise ProtocolError("trame client non masquée")
    if n > MAX_MESSAGE:
        raise ProtocolError("trame trop grande")
    if opcode >= 0x8 and (not fin or n > 125):
        raise ProtocolError("trame de contrôle invalide")
    key = await reader.readexactly(4) if masked else b""
    data = await reader.readexactly(n)
    if masked:
        data = apply_mask(data, key)
    return fin, opcode, data


class WebSocket:
    def __init__(self, reader, writer, is_client=False):
        self.reader = reader
        self.writer = writer
        self.is_client = is_client
        self._lock = asyncio.Lock()
        self.closed = False

    async def _send_raw(self, frame: bytes):
        async with self._lock:
            self.writer.write(frame)
            await self.writer.drain()

    def _mask(self):
        return os.urandom(4) if self.is_client else None

    async def send_text(self, text: str):
        await self._send_raw(encode_frame(OP_TEXT, text.encode("utf-8"), self._mask()))

    async def recv(self):
        """Prochain message texte, ou None quand la connexion est fermée."""
        buf = b""
        started = False
        while True:
            fin, op, data = await read_frame(self.reader, require_mask=not self.is_client)
            if op == OP_CLOSE:
                if not self.closed:
                    self.closed = True
                    try:
                        await self._send_raw(encode_frame(OP_CLOSE, data[:2], self._mask()))
                    except Exception:
                        pass
                return None
            if op == OP_PING:
                await self._send_raw(encode_frame(OP_PONG, data, self._mask()))
                continue
            if op == OP_PONG:
                continue
            if op == OP_BIN:
                raise ProtocolError("messages binaires non pris en charge")
            if op == OP_TEXT:
                if started:
                    raise ProtocolError("nouveau message pendant une fragmentation")
                started = True
                buf = data
            elif op == OP_CONT:
                if not started:
                    raise ProtocolError("fragment orphelin")
                buf += data
            else:
                raise ProtocolError("opcode inconnu")
            if len(buf) > MAX_MESSAGE:
                raise ProtocolError("message trop grand")
            if fin:
                return buf.decode("utf-8")

    async def close(self, code=1000):
        if not self.closed:
            self.closed = True
            try:
                await self._send_raw(encode_frame(OP_CLOSE, struct.pack(">H", code), self._mask()))
            except Exception:
                pass
        try:
            self.writer.close()
        except Exception:
            pass


async def server_handshake(reader, writer):
    """Poignée de main côté serveur. Retourne les en-têtes HTTP si la connexion devient un WebSocket,
    sinon None. Répond aussi à GET /health (utile pour l'hébergeur)."""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return None
    if len(head) > 8192:
        return None
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    path = parts[1] if len(parts) > 1 else "/"
    if parts[0] != "GET":
        writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        return None
    is_ws = ("websocket" in headers.get("upgrade", "").lower()
             and "upgrade" in headers.get("connection", "").lower()
             and "sec-websocket-key" in headers)
    if not is_ws:
        body = b"ok" if path.startswith("/health") else b"Domino server"
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
        return None
    resp = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Accept: " + accept_key(headers["sec-websocket-key"]) + "\r\n\r\n")
    writer.write(resp.encode())
    await writer.drain()
    return headers


async def client_connect(host, port, path="/", headers=None):
    """Client WebSocket (utilisé par les tests)."""
    reader, writer = await asyncio.open_connection(host, port)
    key = base64.b64encode(os.urandom(16)).decode()
    extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    writer.write((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n{extra}\r\n").encode())
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    if b" 101 " not in head.split(b"\r\n")[0] or accept_key(key).encode() not in head:
        raise ProtocolError("poignée de main refusée")
    return WebSocket(reader, writer, is_client=True)
