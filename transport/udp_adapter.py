import struct
import math
from dataclasses import dataclass
import queue
import random
import socket
import threading
import time

from common.MessageType import MessageType
from common.Packet import Packet
from common.PacketCodec import PacketCodec
from common.PacketHeader import PacketHeader
from common.ProtocolConstants import ProtocolConstants

_SEQUENCE_MASK = 0xFFFFFFFF
_ACK_FORMAT = "!IQ"  # cumulative sequence (32 bit) + SACK bitmap (64 bit)
_HANDSHAKE_ACK = 1
_MAX_DATAGRAM_SIZE = ProtocolConstants.MAX_PACKET_SIZE + 1

def _encode_ack(cumulative: int, selective: set[int], window_size: int = 64) -> bytes:
    if type(cumulative) is not int or not 0 <= cumulative <= _SEQUENCE_MASK:
        raise ValueError("Invalid cumulative sequence")
    if type(window_size) is not int or not 1 <= window_size <= 64:
        raise ValueError("window_size must be between 1 and 64")

    bitmap = 0
    for sequence in selective:
        if type(sequence) is not int or not 0 <= sequence <= _SEQUENCE_MASK:
            raise ValueError("Invalid selective sequence")
        distance = (sequence - cumulative) & _SEQUENCE_MASK
        if distance < window_size:
            bitmap |= 1 << distance

    return struct.pack(_ACK_FORMAT, cumulative, bitmap)

def _seq_before(sequence: int, boundary: int) -> bool:
    distance = (boundary - sequence) & _SEQUENCE_MASK
    return 0 < distance < 0x80000000

def _decode_ack(payload: bytes, window_size: int = 64) -> tuple[int, set[int]]:
    if type(window_size) is not int or not 1 <= window_size <= 64:
        raise ValueError("window_size must be between 1 and 64")
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError("ACK payload must be bytes")
    if len(payload) != struct.calcsize(_ACK_FORMAT):
        raise ValueError("Invalid ACK payload length")

    cumulative, bitmap = struct.unpack(_ACK_FORMAT, payload)
    if bitmap >> window_size:
        raise ValueError("ACK bitmap exceeds the configured window")

    selective = {
        (cumulative + bit) & _SEQUENCE_MASK
        for bit in range(window_size)
        if bitmap & (1 << bit)
    }
    return cumulative, selective

@dataclass(frozen=True)
class TransportConfig:
    window_size: int = 16
    segment_size: int = 1000
    retransmit_timeout: float = 0.25
    max_retries: int = 12
    socket_poll_interval: float = 0.1

    def __post_init__(self):
        if type(self.window_size) is not int or not 1 <= self.window_size <= 64:
            raise ValueError("window_size must be between 1 and 64")

        max_payload = (
            ProtocolConstants.MAX_PACKET_SIZE
            - ProtocolConstants.HEADER_SIZE
        )
        if type(self.segment_size) is not int or not 1 <= self.segment_size <= max_payload:
            raise ValueError("segment_size exceeds the UDP packet payload limit")

        if (
            isinstance(self.retransmit_timeout, bool)
            or not isinstance(self.retransmit_timeout, (int, float))
            or not math.isfinite(self.retransmit_timeout)
            or self.retransmit_timeout <= 0
        ):
            raise ValueError("retransmit_timeout must be positive and finite")

        if type(self.max_retries) is not int or self.max_retries < 1:
            raise ValueError("max_retries must be positive")

        if (
            isinstance(self.socket_poll_interval, bool)
            or not isinstance(self.socket_poll_interval, (int, float))
            or not math.isfinite(self.socket_poll_interval)
            or self.socket_poll_interval <= 0
        ):
            raise ValueError("socket_poll_interval must be positive and finite")




class ReliableUDPSocket:
    """Một đầu kết nối TCP-like, truyền datagram qua UDP."""

    def __init__(self, config: TransportConfig | None = None):
        self.config = config or TransportConfig()
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind(("0.0.0.0", 0))
        self._udp.settimeout(self.config.socket_poll_interval)
        self._write_closed = False
        self._remote = None
        self.connection_id = 0
        self._sender_id = random.getrandbits(32)
        self._send_next = 0
        self._recv_next = 0
        self._server_owner = None
        self._closed = False
        self._accepted = False
        self._send_base = 0
        self._send_pending = {}
        self._recv_pending = {}
        self._stream = bytearray()
        self._condition = threading.Condition()
        self._send_lock = threading.Lock()
        self._receiver = None
        self._timeout = None
        self._eof = False
        self._connected = False

    @classmethod
    def _server_connection(
        cls, owner, address, connection_id, peer_sequence, local_sequence, config
    ):
        connection = cls.__new__(cls)
        connection.config = config
        connection._udp = owner._udp
        connection._remote = address
        connection.connection_id = connection_id
        connection._sender_id = random.getrandbits(32)
        connection._send_next = local_sequence
        connection._recv_next = peer_sequence
        connection._server_owner = owner
        connection._closed = False
        connection._write_closed = False
        connection._accepted = False
        connection._send_base = local_sequence
        connection._send_pending = {}
        connection._recv_pending = {}
        connection._stream = bytearray()
        connection._condition = threading.Condition()
        connection._send_lock = threading.Lock()
        connection._receiver = None
        connection._timeout = None
        connection._eof = False
        connection._connected = True
        
        return connection

    def _packet(self, message_type, sequence=0, payload=b"", flags=0):
        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            message_type,
            flags,
            self.connection_id,
            sequence & _SEQUENCE_MASK,
            len(payload),
            self._sender_id,
            0,
        )
        return Packet(header, payload)

    def _send_packet(self, packet):
        data = PacketCodec.encode(packet)
        if self._server_owner is not None:
            self._server_owner._udp.sendto(data, self._remote)
        else:
            self._udp.sendto(data, self._remote)

    def connect(self, address, timeout=None):
        if self._remote is not None or self._closed:
            raise OSError("socket is already connected or closed")

        self._remote = (socket.gethostbyname(address[0]), address[1])
        self.connection_id = random.SystemRandom().randrange(1, 0xFFFFFFFF)
        self._send_next = random.getrandbits(32)

        client_sequence = self._send_next
        syn = self._packet(MessageType.RUDP_SYN, client_sequence)
        deadline = None if timeout is None else time.monotonic() + timeout

        while True:
            self._udp.sendto(PacketCodec.encode(syn), self._remote)
            wait_time = self.config.retransmit_timeout

            if deadline is not None:
                wait_time = min(wait_time, deadline - time.monotonic())
                if wait_time <= 0:
                    raise TimeoutError("reliable UDP handshake timed out")

            self._udp.settimeout(wait_time)

            try:
                data, source = self._udp.recvfrom(_MAX_DATAGRAM_SIZE)
            except socket.timeout:
                continue

            if source != self._remote or len(data) > ProtocolConstants.MAX_PACKET_SIZE:
                continue

            try:
                response = PacketCodec.decode(data)
            except (TypeError, ValueError):
                continue

            header = response.getHeader()
            if (
                header.messageType != MessageType.RUDP_SYN_ACK
                or header.streamID != self.connection_id
                or len(response.getPayload()) != 4
            ):
                continue

            echoed_sequence = struct.unpack("!I", response.getPayload())[0]
            if echoed_sequence != client_sequence:
                continue

            self._recv_next = header.sequenceNumber
            ack_payload = _encode_ack(
                self._recv_next, set(), self.config.window_size
            )
            self._send_packet(
                self._packet(
                    MessageType.RUDP_ACK,
                    self._recv_next,
                    ack_payload,
                    flags=_HANDSHAKE_ACK,
                )
            )
            self._udp.settimeout(self.config.socket_poll_interval)
            self._send_base = self._send_next
            self._connected = True
            self._start_receiver()
            return

    def getpeername(self):
        if self._remote is None:
            raise OSError("socket is not connected")
        return self._remote

    def getsockname(self):
        return self._udp.getsockname()

    def close(self):
        if self._closed:
            return
        try:
            self._send_fin()
        except (OSError, TimeoutError):
            pass
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        if self._server_owner is not None:
            self._server_owner._remove(self)
        else:
            self._udp.close()

    def _start_receiver(self):
        if self._server_owner is not None or self._receiver is not None:
            return

        self._receiver = threading.Thread(
            target=self._receive_loop,
            name=f"reliable-udp-{self.connection_id}",
            daemon=True,
        )
        self._receiver.start()

    def _receive_loop(self):
        while not self._closed:
            try:
                data, source = self._udp.recvfrom(_MAX_DATAGRAM_SIZE)
            except socket.timeout:
                continue
            except OSError:
                return

            if source != self._remote or len(data) > ProtocolConstants.MAX_PACKET_SIZE:
                continue

            try:
                packet = PacketCodec.decode(data)
            except (TypeError, ValueError):
                continue

            if packet.getHeader().streamID == self.connection_id:
                self._ingest(packet)
            
            

    def _ingest(self, packet):
        header = packet.getHeader()
        kind = header.messageType

        if kind == MessageType.RUDP_ACK:
            if header.flags == _HANDSHAKE_ACK:
                return

            try:
                cumulative, selective = _decode_ack(
                    packet.getPayload(), self.config.window_size
                )
            except ValueError:
                return

            with self._condition:
                old_base = self._send_base
                advance = (cumulative - old_base) & _SEQUENCE_MASK
                sent = (self._send_next - old_base) & _SEQUENCE_MASK
                if advance and advance > min(sent, self.config.window_size):
                    return
                if advance:
                    self._send_base = cumulative
                for sequence in list(self._send_pending):
                    sent_offset = (sequence - old_base) & _SEQUENCE_MASK
                    cumulatively_acked = advance and sent_offset < advance
                    selectively_acked = sequence in selective and sent_offset < sent
                    if cumulatively_acked or selectively_acked:
                        self._send_pending.pop(sequence, None)
                self._condition.notify_all()
            return

        if kind not in (MessageType.RUDP_DATA, MessageType.RUDP_FIN):
            return
        if kind == MessageType.RUDP_FIN and packet.getPayload():
            return

        sequence = header.sequenceNumber
        distance = (sequence - self._recv_next) & _SEQUENCE_MASK

        with self._condition:
            if (
                distance < self.config.window_size
                and sequence not in self._recv_pending
            ):
                self._recv_pending[sequence] = (kind, packet.getPayload())

                while self._recv_next in self._recv_pending:
                    delivered_kind, payload = self._recv_pending.pop(self._recv_next)
                    if delivered_kind == MessageType.RUDP_FIN:
                        self._eof = True
                    else:
                        self._stream.extend(payload)
                    self._recv_next = (self._recv_next + 1) & _SEQUENCE_MASK

            ack_payload = _encode_ack(
                self._recv_next,
                set(self._recv_pending),
                self.config.window_size,
            )
            self._condition.notify_all()

        self._send_packet(
            self._packet(MessageType.RUDP_ACK, self._recv_next, ack_payload)
        )

    def sendall(self, data):
        if self._closed or self._write_closed or not self._connected:
            raise OSError("socket is not writable")
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")

        data = memoryview(data)
        offset = 0

        with self._send_lock:
            while offset < len(data):
                with self._condition:
                    while (
                        (self._send_next - self._send_base) & _SEQUENCE_MASK
                    ) >= self.config.window_size:
                        self._retransmit_due_locked()
                        self._condition.wait(self.config.retransmit_timeout)

                    sequence = self._send_next
                    self._send_next = (sequence + 1) & _SEQUENCE_MASK
                    chunk = bytes(data[offset:offset + self.config.segment_size])
                    packet = self._packet(
                        MessageType.RUDP_DATA,
                        sequence,
                        chunk,
                    )
                    self._send_pending[sequence] = [
                        packet,
                        time.monotonic(),
                        0,
                    ]

                self._send_packet(packet)
                offset += len(chunk)

            with self._condition:
                while self._send_pending:
                    self._retransmit_due_locked()
                    self._condition.wait(self.config.retransmit_timeout)

    def _retransmit_due_locked(self):
        now = time.monotonic()

        for entry in self._send_pending.values():
            packet, sent_at, retries = entry
            if now - sent_at < self.config.retransmit_timeout:
                continue
            if retries >= self.config.max_retries:
                raise TimeoutError("reliable UDP retry limit exceeded")

            self._send_packet(packet)
            entry[1] = now
            entry[2] = retries + 1

    def recv(self, size):
        if type(size) is not int or size < 0:
            raise ValueError("recv size must be a non-negative integer")
        if size == 0:
            return b""

        deadline = None if self._timeout is None else time.monotonic() + self._timeout

        with self._condition:
            while not self._stream and not self._eof and not self._closed:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise socket.timeout("timed out")
                self._condition.wait(remaining)

            if not self._stream:
                return b""

            count = min(size, len(self._stream))
            result = bytes(self._stream[:count])
            del self._stream[:count]
            return result

    def settimeout(self, timeout):
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError("timeout must be non-negative and finite")
        self._timeout = timeout

    def gettimeout(self):
        return self._timeout
    
    def _send_fin(self):
        if self._closed or self._write_closed:
            return

        with self._send_lock:
            if self._closed or self._write_closed:
                return
            self._write_closed = True

            with self._condition:
                sequence = self._send_next
                self._send_next = (sequence + 1) & _SEQUENCE_MASK
                packet = self._packet(MessageType.RUDP_FIN, sequence)
                self._send_pending[sequence] = [
                    packet,
                    time.monotonic(),
                    0,
                ]

            self._send_packet(packet)

            with self._condition:
                while sequence in self._send_pending:
                    self._retransmit_due_locked()
                    self._condition.wait(self.config.retransmit_timeout)

    def shutdown(self, how=socket.SHUT_RDWR):
        if how in (socket.SHUT_WR, socket.SHUT_RDWR):
            self._send_fin()

        if how in (socket.SHUT_RD, socket.SHUT_RDWR):
            with self._condition:
                self._eof = True
                self._condition.notify_all()
class ReliableUDPServer:
    """Listener that creates one virtual connection per accepted UDP client."""

    def __init__(
        self,
        host="0.0.0.0",
        port=0,
        config: TransportConfig | None = None,
    ):
        self.config = config or TransportConfig()
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind((host, port))
        self._udp.settimeout(self.config.socket_poll_interval)

        self._connections = {}
        self._accepted = queue.Queue()
        self._lock = threading.Lock()
        self._closed = False
        self._receiver = None

    @property
    def port(self):
        return self._udp.getsockname()[1]

    def start(self):
        if self._receiver is None:
            self._receiver = threading.Thread(
                target=self._receive_loop,
                name="reliable-udp-listener",
                daemon=True,
            )
            self._receiver.start()
        return self

    def _receive_loop(self):
        while not self._closed:
            try:
                data, address = self._udp.recvfrom(_MAX_DATAGRAM_SIZE)
            except socket.timeout:
                continue
            except OSError:
                return

            if len(data) > ProtocolConstants.MAX_PACKET_SIZE:
                continue

            try:
                packet = PacketCodec.decode(data)
            except (TypeError, ValueError):
                continue

            header = packet.getHeader()
            key = (address, header.streamID)

            if header.messageType == MessageType.RUDP_SYN:
                with self._lock:
                    connection = self._connections.get(key)
                    if connection is None:
                        local_sequence = random.getrandbits(32)
                        connection = ReliableUDPSocket._server_connection(
                            self,
                            address,
                            header.streamID,
                            header.sequenceNumber,
                            local_sequence,
                            self.config,
                        )
                        self._connections[key] = connection

                syn_ack = connection._packet(
                    MessageType.RUDP_SYN_ACK,
                    connection._send_next,
                    struct.pack("!I", header.sequenceNumber),
                )
                self._udp.sendto(PacketCodec.encode(syn_ack), address)
                continue

            connection = self._connections.get(key)
            if connection is None:
                continue

            if (
                header.messageType == MessageType.RUDP_ACK
                and header.flags == _HANDSHAKE_ACK
            ):
                if not connection._accepted:
                    connection._accepted = True
                    self._accepted.put(connection)
                continue

            connection._ingest(packet)

    def accept(self, timeout=None):
        if self._closed:
            raise OSError("server is closed")
        self.start()
        try:
            return self._accepted.get(timeout=timeout)
        except queue.Empty as error:
            raise socket.timeout("accept timed out") from error

    def _remove(self, connection):
        key = (connection._remote, connection.connection_id)
        with self._lock:
            self._connections.pop(key, None)

    def close(self):
        if self._closed:
            return
        self._closed = True
        with self._lock:
            connections = list(self._connections.values())
            self._connections.clear()

        for connection in connections:
            with connection._condition:
                connection._closed = True
                connection._write_closed = True
                connection._condition.notify_all()

        self._udp.close()
