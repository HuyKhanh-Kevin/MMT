import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from client.Client import Client
from client.client_listener import Listener
from common.FileChunkCodec import FileChunkCodec
from common.JsonPayloadCodec import JsonPayloadCodec
from common.MessageType import MessageType
from common.Packet import Packet
from common.PacketCodec import PacketCodec
from common.PacketHeader import PacketHeader
from common.PacketIO import PacketIO
from common.ProtocolConstants import ProtocolConstants
from common.UdpPacketIO import UdpPacketIO
from common.payload import FileID
from common.payload.FileChunk import FileChunk
from common.payload.FileReq import FileReq
from file_transmission.file_connection import FileConnection
from file_transmission.file_transfer import FileTransfer
from server.tcp_server import TCPServer


class RecordingListener(Listener):
    def __init__(self):
        self.messages = []
        self.errors = []
        self.users = []
        self.presence = []
        self.logouts = []
        self.event = threading.Event()

    def display_user_list(self, users):
        self.users = list(users)
        self.event.set()

    def display_message(self, sender_id, message):
        self.messages.append((sender_id, message))
        self.event.set()

    def display_signup_response(self, status, reason):
        pass

    def display_login_response(self, status, reason):
        pass

    def display_logout_response(self, status):
        self.logouts.append(status)
        self.event.set()

    def display_error(self, code, message):
        self.errors.append((code, message))
        self.event.set()

    def display_presence(self, update):
        self.presence.append(update)


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class TestSystemEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.server = TCPServer("127.0.0.1", 0, 0, self.tmp / "accounts.json")
        self.server.start()
        self.clients = []

    def tearDown(self):
        for client, conn, _ft, _lst in self.clients:
            client.close_connection()
            conn.close_connection()
        self.server.close()
        self.tmpdir.cleanup()

    def _spawn_client(self, username, password="password123"):
        conn = FileConnection()
        client = Client(
            "127.0.0.1",
            self.server.tcp_port,
            self.server.udp_port,
            conn.get_peer_tcp_port(),
            conn.get_file_udp_port(),
        )
        ft = FileTransfer(client)
        ft.destination_path = self.tmp / f"downloads_{username}"
        ft.destination_path.mkdir(parents=True, exist_ok=True)
        ft.set_file_connection(conn)
        client.set_file_transfer(ft)

        listener = RecordingListener()
        client.set_listener(listener)

        conn.start_accepting()
        threading.Thread(target=ft.peer_udp_receiving_loop, daemon=True).start()

        self.assertEqual(client.signup(username, password).status, "success")
        self.assertEqual(client.login(username, password).status, "success")
        self.clients.append((client, conn, ft, listener))
        return client, conn, ft, listener

    def test_packet_and_chunk_codecs(self):
        fid = FileID.new_file_id()
        chunk = FileChunk(fid, b"hello chunk" * 20)
        encoded = FileChunkCodec.encode(chunk)
        self.assertEqual(len(encoded), ProtocolConstants.CHUNK_METADATA_SIZE + len(chunk.payload_data))
        decoded = FileChunkCodec.decode(encoded)
        self.assertEqual(decoded, chunk)

        hdr = PacketHeader(ProtocolConstants.PROTOCOL_VERSION, MessageType.FILE_CHUNK, 1, 1, 7, len(encoded), 1, 2)
        wire = PacketCodec.encode(Packet(hdr, encoded))
        reparsed = PacketCodec.decode(wire)
        self.assertEqual(reparsed.header, hdr)
        self.assertEqual(reparsed.payload, encoded)

    def test_auth_chat_and_malformed_chat_resilience(self):
        alice, _, _, lst_a = self._spawn_client("alice")
        bob, _, _, lst_b = self._spawn_client("bob")

        # Online user discovery
        users = alice.request_user_list()
        self.assertEqual({u.username for u in users}, {"alice", "bob"})

        # Private and global chat
        alice.send_private_chat(bob.user_id, "secret hi")
        self.assertTrue(wait_until(lambda: (alice.user_id, "secret hi") in lst_b.messages))

        bob.send_global_chat("hello room")
        self.assertTrue(wait_until(lambda: (bob.user_id, "hello room") in lst_a.messages))

        # Offline recipient returns error 2001 instead of silently dropping
        alice.send_private_chat(9999, "anyone there?")
        self.assertTrue(wait_until(lambda: any(code == 2001 for code, _ in lst_a.errors)))

        # Malformed CHAT_MESSAGE must be rejected by server and MUST NOT disconnect Bob
        bad_payload = b"{not valid json"
        bad_pkt = Packet(
            PacketHeader(
                ProtocolConstants.PROTOCOL_VERSION,
                MessageType.CHAT_MESSAGE,
                0,
                alice.get_outgoing_stream(0),
                alice._next_sequence(),
                len(bad_payload),
                alice.user_id,
                0,
            ),
            bad_payload,
        )
        with alice._tcp_send_lock:
            PacketIO.writePacket(alice._tcp, bad_pkt)

        self.assertTrue(wait_until(lambda: any(code == 1003 for code, _ in lst_a.errors)))
        self.assertTrue(bob.running)

        # Bob can still receive valid messages afterwards
        alice.send_private_chat(bob.user_id, "still alive")
        self.assertTrue(wait_until(lambda: (alice.user_id, "still alive") in lst_b.messages))

    def test_path_traversal_rejected(self):
        alice, _, ft_a, lst_a = self._spawn_client("alice")
        bob, conn_b, ft_b, _ = self._spawn_client("bob")

        evil_req = FileReq(
            FileID.new_file_id(),
            "../../escaped.txt",
            10,
            1,
            hashlib.sha256(b"0123456789").hexdigest(),
            ft_a.connection.get_file_udp_port(),
        )
        payload = JsonPayloadCodec.encode(evil_req)
        pkt = Packet(
            PacketHeader(
                ProtocolConstants.PROTOCOL_VERSION,
                MessageType.FILE_REQUEST,
                0,
                alice.get_outgoing_stream(bob.user_id),
                0,
                len(payload),
                alice.user_id,
                bob.user_id,
            ),
            payload,
        )
        ft_a.peer_tcp_sending("127.0.0.1", conn_b.get_peer_tcp_port(), pkt)

        self.assertTrue(wait_until(lambda: any(code == 1003 for code, _ in lst_a.errors)))
        self.assertFalse((self.tmp / "escaped.txt").exists())
        self.assertEqual(len(ft_b.active_transfer), 0)

    def test_three_peers_localhost_transfer_and_duplicate_filename(self):
        alice, _, ft_a, _ = self._spawn_client("alice")
        bob, _, ft_b, _ = self._spawn_client("bob")
        charlie, _, ft_c, _ = self._spawn_client("charlie")

        data_b = os.urandom(35_000)   # 35 chunks -> exercises sliding window & slow start
        data_c = os.urandom(12_500)
        file_b = self.tmp / "sample.bin"
        file_c = self.tmp / "other.bin"
        file_b.write_bytes(data_b)
        file_c.write_bytes(data_c)

        # Alice sends to Bob using peer_endpoint()
        ep_b = alice.peer_endpoint(bob.user_id)
        fid1, pkt1 = ft_a.create_file_request_packet(bob.user_id, str(file_b), ep_b.file_udp[0], ep_b.file_udp[1])
        ft_a.peer_tcp_sending(ep_b.tcp[0], ep_b.tcp[1], pkt1)
        self.assertTrue(wait_until(lambda: fid1 not in ft_a.active_transfer and fid1 not in ft_b.active_transfer, timeout=10.0))
        self.assertEqual((ft_b.destination_path / "sample.bin").read_bytes(), data_b)

        # Alice sends to Charlie on the SAME IP (127.0.0.1) — must NOT misroute to Bob!
        ep_c = alice.peer_endpoint(charlie.user_id)
        fid2, pkt2 = ft_a.create_file_request_packet(charlie.user_id, str(file_c), ep_c.file_udp[0], ep_c.file_udp[1])
        ft_a.peer_tcp_sending(ep_c.tcp[0], ep_c.tcp[1], pkt2)
        self.assertTrue(wait_until(lambda: fid2 not in ft_a.active_transfer and fid2 not in ft_c.active_transfer, timeout=10.0))
        self.assertEqual((ft_c.destination_path / "other.bin").read_bytes(), data_c)
        self.assertFalse((ft_b.destination_path / "other.bin").exists())

        # Sending same filename a second time auto-renames instead of failing with Invalid payload
        fid3, pkt3 = ft_a.create_file_request_packet(bob.user_id, str(file_b), ep_b.file_udp[0], ep_b.file_udp[1])
        ft_a.peer_tcp_sending(ep_b.tcp[0], ep_b.tcp[1], pkt3)
        self.assertTrue(wait_until(lambda: fid3 not in ft_a.active_transfer and fid3 not in ft_b.active_transfer, timeout=10.0))
        self.assertEqual((ft_b.destination_path / "sample (1).bin").read_bytes(), data_b)

        # Zero-byte file transfer works cleanly
        empty = self.tmp / "empty.txt"
        empty.write_bytes(b"")
        fid4, pkt4 = ft_a.create_file_request_packet(bob.user_id, str(empty), ep_b.file_udp[0], ep_b.file_udp[1])
        ft_a.peer_tcp_sending(ep_b.tcp[0], ep_b.tcp[1], pkt4)
        self.assertTrue(wait_until(lambda: fid4 not in ft_a.active_transfer and fid4 not in ft_b.active_transfer, timeout=5.0))
        self.assertEqual((ft_b.destination_path / "empty.txt").read_bytes(), b"")

    def test_packet_loss_retransmission_and_sliding_window(self):
        alice, _, ft_a, _ = self._spawn_client("alice")
        bob, _, ft_b, _ = self._spawn_client("bob")

        payload_data = os.urandom(20_000)  # 20 chunks
        src = self.tmp / "lossy.bin"
        src.write_bytes(payload_data)

        # Drop chunk #2 and #7 once each, and count total UDP sends to verify no packet storm
        dropped = set()
        send_count = 0
        max_inflight = 0
        orig_send = UdpPacketIO.sendPacket

        def lossy_send(sock, dest, pkt):
            nonlocal send_count, max_inflight
            if pkt.header.messageType == MessageType.FILE_CHUNK:
                send_count += 1
                for s in ft_a.active_transfer.values():
                    max_inflight = max(max_inflight, len(s.pending_chunks))
                seq = pkt.header.sequenceNumber
                if seq in (2, 7) and seq not in dropped:
                    dropped.add(seq)
                    return
            orig_send(sock, dest, pkt)

        UdpPacketIO.sendPacket = staticmethod(lossy_send)
        try:
            ep_b = alice.peer_endpoint(bob.user_id)
            fid, pkt = ft_a.create_file_request_packet(bob.user_id, str(src), ep_b.file_udp[0], ep_b.file_udp[1])
            ft_a.peer_tcp_sending(ep_b.tcp[0], ep_b.tcp[1], pkt)
            self.assertTrue(wait_until(lambda: fid not in ft_a.active_transfer and fid not in ft_b.active_transfer, timeout=15.0))
        finally:
            UdpPacketIO.sendPacket = orig_send

        self.assertEqual((ft_b.destination_path / "lossy.bin").read_bytes(), payload_data)
        self.assertGreater(max_inflight, 1, "Sliding window must allow >1 chunk in flight")
        self.assertLess(send_count, 40, f"Retransmission storm detected ({send_count} sends for 20 chunks)")

    def test_checksum_mismatch_keeps_udp_thread_alive(self):
        alice, _, ft_a, lst_a = self._spawn_client("alice")
        bob, _, ft_b, _ = self._spawn_client("bob")

        src = self.tmp / "corrupt.bin"
        src.write_bytes(b"A" * 2048)

        ep_b = alice.peer_endpoint(bob.user_id)
        fid, pkt = ft_a.create_file_request_packet(bob.user_id, str(src), ep_b.file_udp[0], ep_b.file_udp[1])
        # Corrupt the expected checksum in FILE_REQUEST before sending
        req = JsonPayloadCodec.decode(pkt.payload, FileReq)
        bad_req = FileReq(req.file_id, req.file_name, req.file_size, req.total_chunks, "0" * 64, req.sender_udp_port)
        bad_payload = JsonPayloadCodec.encode(bad_req)
        bad_pkt = Packet(
            PacketHeader(
                pkt.header.version,
                pkt.header.messageType,
                pkt.header.flags,
                pkt.header.streamID,
                pkt.header.sequenceNumber,
                len(bad_payload),
                pkt.header.senderID,
                pkt.header.receiverID,
            ),
            bad_payload,
        )
        ft_a.peer_tcp_sending(ep_b.tcp[0], ep_b.tcp[1], bad_pkt)

        # Sender receives ERROR_FILE 3002 and corrupted file is deleted on receiver
        self.assertTrue(wait_until(lambda: any(code == 3002 for code, _ in lst_a.errors), timeout=5.0))
        self.assertFalse((ft_b.destination_path / "corrupt.bin").exists())
        self.assertEqual(len(ft_b.active_transfer), 0)

        # Verify Bob's UDP receiver thread is STILL ALIVE by sending a valid file right after
        ok_src = self.tmp / "after_corrupt.bin"
        ok_src.write_bytes(b"B" * 3000)
        fid2, pkt2 = ft_a.create_file_request_packet(bob.user_id, str(ok_src), ep_b.file_udp[0], ep_b.file_udp[1])
        ft_a.peer_tcp_sending(ep_b.tcp[0], ep_b.tcp[1], pkt2)
        self.assertTrue(wait_until(lambda: fid2 not in ft_a.active_transfer and fid2 not in ft_b.active_transfer, timeout=5.0))
        self.assertEqual((ft_b.destination_path / "after_corrupt.bin").read_bytes(), b"B" * 3000)


if __name__ == "__main__":
    unittest.main()
