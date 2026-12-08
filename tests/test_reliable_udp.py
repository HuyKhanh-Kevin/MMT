import unittest
import socket
from common.MessageType import MessageType
from transport.udp_adapter import _decode_ack, _encode_ack
from transport.udp_adapter import TransportConfig
from common.MessageType import MessageType
from common.Packet import Packet
from common.PacketCodec import PacketCodec
from common.PacketHeader import PacketHeader
from common.ProtocolConstants import ProtocolConstants
from transport.udp_adapter import (
    ReliableUDPServer,
    ReliableUDPSocket,
    TransportConfig,
)

class TestReliableUDPMessageTypes(unittest.TestCase):
    def test_transport_message_types_are_valid(self):
        for message_type in range(21, 26):
            with self.subTest(message_type=message_type):
                self.assertTrue(MessageType.isValidMessage(message_type))

    def test_selective_ack_round_trip(self):
        cumulative = 0xFFFFFFFE
        received_out_of_order = {0xFFFFFFFF, 0, 3}

        payload = _encode_ack(
            cumulative,
            received_out_of_order,
            window_size=8,
        )
        decoded_cumulative, decoded_received = _decode_ack(
            payload,
            window_size=8,
        )

        self.assertEqual(cumulative, decoded_cumulative)
        self.assertEqual(received_out_of_order, decoded_received)

class TestTransportConfig(unittest.TestCase):
    def test_default_configuration(self):
        config = TransportConfig()

        self.assertEqual(16, config.window_size)
        self.assertEqual(1000, config.segment_size)
        self.assertEqual(0.25, config.retransmit_timeout)
        self.assertEqual(12, config.max_retries)

    def test_window_cannot_exceed_sack_bitmap(self):
        with self.assertRaises(ValueError):
            TransportConfig(window_size=65)

    def test_segment_cannot_exceed_packet_payload_limit(self):
        with self.assertRaises(ValueError):
            TransportConfig(segment_size=1177)

    def test_timeout_and_retry_limit_must_be_positive(self):
        with self.assertRaises(ValueError):
            TransportConfig(retransmit_timeout=0)

        with self.assertRaises(ValueError):
            TransportConfig(max_retries=0)

    def test_transport_data_frame_uses_existing_packet_codec(self):
        payload = b"transport bytes"
        packet = Packet(
            PacketHeader(
                ProtocolConstants.PROTOCOL_VERSION,
                MessageType.RUDP_DATA,
                0,
                1234,  # connection ID
                17,    # transport sequence number
                len(payload),
                1,
                2,
            ),
            payload,
        )

        wire = PacketCodec.encode(packet)
        decoded = PacketCodec.decode(wire)

        self.assertEqual(ProtocolConstants.HEADER_SIZE + len(payload), len(wire))
        self.assertEqual(MessageType.RUDP_DATA, decoded.getHeader().getMessageType())
        self.assertEqual(1234, decoded.getHeader().getStreamID())
        self.assertEqual(17, decoded.getHeader().getSequenceNumber())
        self.assertEqual(payload, decoded.getPayload())

class TestReliableUDPHandshake(unittest.TestCase):
    def test_connect_and_accept_share_connection_id(self):
        config = TransportConfig(
            window_size=8,
            segment_size=400,
            retransmit_timeout=0.05,
        )
        server = ReliableUDPServer("127.0.0.1", 0, config=config).start()
        client = ReliableUDPSocket(config=config)
        accepted = None

        try:
            client.connect(("127.0.0.1", server.port), timeout=2)
            accepted = server.accept(timeout=2)

            self.assertNotEqual(0, client.connection_id)
            self.assertEqual(client.connection_id, accepted.connection_id)
        finally:
            client.close()
            if accepted is not None:
                accepted.close()
            server.close()

class TestReliableUDPStream(unittest.TestCase):
    def test_sendall_and_recv_reassemble_multiple_segments(self):
        config = TransportConfig(
            window_size=8,
            segment_size=100,
            retransmit_timeout=0.05,
        )
        server = ReliableUDPServer("127.0.0.1", 0, config=config).start()
        client = ReliableUDPSocket(config=config)
        accepted = None

        try:
            client.connect(("127.0.0.1", server.port), timeout=2)
            accepted = server.accept(timeout=2)

            sent = bytes(range(256)) * 10
            client.sendall(sent)

            received = bytearray()
            while len(received) < len(sent):
                received.extend(accepted.recv(137))

            self.assertEqual(sent, bytes(received))
        finally:
            client.close()
            if accepted is not None:
                accepted.close()
            server.close()

class TestReliableUDPConcurrentClients(unittest.TestCase):
    @staticmethod
    def read_exact(connection, size):
        result = bytearray()
        while len(result) < size:
            part = connection.recv(min(137, size - len(result)))
            if not part:
                break
            result.extend(part)
        return bytes(result)

    def test_two_clients_and_retransmission(self):
        config = TransportConfig(
            window_size=8,
            segment_size=200,
            retransmit_timeout=0.05,
        )
        server = ReliableUDPServer("127.0.0.1", 0, config=config).start()
        clients = []
        accepted = []

        try:
            for _ in range(2):
                client = ReliableUDPSocket(config=config)
                client.connect(("127.0.0.1", server.port), timeout=2)
                clients.append(client)

            accepted = [server.accept(timeout=2) for _ in range(2)]

            original_send = clients[0]._send_packet
            dropped = []

            def drop_first_data(packet):
                if (
                    packet.getHeader().messageType == MessageType.RUDP_DATA
                    and not dropped
                ):
                    dropped.append(packet.getHeader().sequenceNumber)
                    return
                original_send(packet)

            clients[0]._send_packet = drop_first_data

            bodies = [b"A" * 2400, b"B" * 1800]
            clients[0].sendall(bodies[0])
            clients[1].sendall(bodies[1])

            received = [
                self.read_exact(connection, len(body))
                for connection, body in zip(accepted, bodies)
            ]

            self.assertEqual(bodies, received)
            self.assertEqual(1, len(dropped))
            self.assertNotEqual(
                clients[0].connection_id,
                clients[1].connection_id,
            )
        finally:
            for connection in clients + accepted:
                connection.close()
            server.close()
class TestReliableUDPShutdown(unittest.TestCase):
    def test_write_shutdown_delivers_eof_after_buffered_data(self):
        config = TransportConfig(
            window_size=8,
            segment_size=200,
            retransmit_timeout=0.05,
        )
        server = ReliableUDPServer("127.0.0.1", 0, config=config).start()
        client = ReliableUDPSocket(config=config)
        accepted = None

        try:
            client.connect(("127.0.0.1", server.port), timeout=2)
            accepted = server.accept(timeout=2)

            message = b"final bytes before FIN"
            client.sendall(message)
            client.shutdown(socket.SHUT_WR)

            received = bytearray()
            while len(received) < len(message):
                received.extend(accepted.recv(100))

            self.assertEqual(message, bytes(received))
            self.assertEqual(b"", accepted.recv(1))
        finally:
            client.close()
            if accepted is not None:
                accepted.close()
            server.close()
if __name__ == "__main__":
    unittest.main()