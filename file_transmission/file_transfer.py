import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from common.ErrorCode import ErrorCode
from common.FileChunkCodec import FileChunkCodec
from common.JsonPayloadCodec import JsonPayloadCodec
from common.MessageType import MessageType
from common.Packet import Packet
from common.PacketHeader import PacketHeader
from common.PacketIO import PacketIO
from common.ProtocolConstants import ProtocolConstants
from common.UdpPacketIO import UdpPacketIO
from common.payload import FileID
from common.payload.ACK import ACK
from common.payload.ErrorFile import ErrorFile
from common.payload.FileAccept import FileAccept
from common.payload.FileChunk import FileChunk
from common.payload.FileDone import FileDone
from common.payload.FileReject import FileReject
from common.payload.FileReq import FileReq
from file_transmission.file_connection import FileConnection
from file_transmission.file_io import FileIO

if TYPE_CHECKING:
    from client.Client import Client

MAX_CHUNK_RETRIES = 10


@dataclass
class PendingChunk:
    chunk_index: int
    packet: Packet
    sent_at: float
    retries: int = 0
    resend: bool = False
    checked: bool = False
    acked: bool = False


@dataclass
class TransferSession:
    file_id: str
    peer_id: int
    peer_udp_address: tuple[str, int]
    file_io: FileIO
    file_size: int
    total_chunk: int
    checksum: str
    tcp_conn: socket.socket | None = None
    rwnd: int = ProtocolConstants.BUFFER_SIZE_FOR_EACH_FILE
    mss: int = ProtocolConstants.MAX_CHUNK_DATA_SIZE
    ssthresh: int = 64 * 1024
    cwnd: int = ProtocolConstants.MAX_CHUNK_DATA_SIZE
    sr_wnd: int = pow(2, 31)
    seq_num: int = 0
    base_chunk_index: int = 0
    done: bool = False
    pending_chunks: dict[tuple[int, int], PendingChunk] = field(default_factory=dict)
    # Receiver out-of-order buffer: seq_num -> decoded file bytes (max MAX_WINDOW_CHUNKS entries)
    expected_seq: int = 0
    buffered_chunks: dict[int, bytes] = field(default_factory=dict)
    cond: threading.Condition = field(default_factory=threading.Condition)


@dataclass
class TimeoutPerTransfer:
    estimated_rtt: float | None = None
    dev_rtt: float | None = None
    timeout_interval: float = 1.0


class FileTransfer:
    def __init__(self, client: "Client"):
        self.client = client
        self.connection: FileConnection
        self.active_transfer: dict[str, TransferSession] = {}
        self.timeout_transfer: dict[str, TimeoutPerTransfer] = {}
        self.lock = threading.Lock()
        self.destination_path: Path = Path.home() / "Downloads"

    def set_file_connection(self, connection: FileConnection):
        self.connection = connection
        self.connection.set_file_transfer(self)

    def _safe_destination(self, filename: str) -> Path:
        if "/" in filename or "\\" in filename:
            raise ValueError("Invalid file name")
        safe_name = Path(filename).name
        if not safe_name or safe_name in (".", "..") or safe_name != filename:
            raise ValueError("Invalid file name")
        base = self.destination_path.resolve()
        target = (base / safe_name).resolve()
        if target.parent != base:
            raise ValueError("Invalid file name")
        return target

    def _finish_sender_session(self, file_id: str) -> TransferSession | None:
        with self.lock:
            session = self.active_transfer.pop(file_id, None)
            self.timeout_transfer.pop(file_id, None)
        if session is not None:
            with session.cond:
                session.done = True
                session.cond.notify_all()
            session.file_io.close_source()
        return session

    def _finish_receiver_session(self, file_id: str, delete_file: bool = False) -> TransferSession | None:
        with self.lock:
            session = self.active_transfer.pop(file_id, None)
        if session is not None:
            if delete_file:
                session.file_io.delete_destination()
            else:
                session.file_io.close_destination()
        return session

    def peer_tcp_sending(self, peer_ip: str, peer_tcp_port: int, packet: Packet) -> None:
        connection = self.connection.connect_peer(peer_ip, peer_tcp_port)
        PacketIO.writePacket(connection, packet)

    def peer_tcp_receiving_loop(
        self, connection: socket.socket, peer_key: tuple[str, int] | None = None
    ) -> None:
        if connection is None:
            return
        try:
            while self.client.running:
                packet = PacketIO.readPacket(connection)
                if packet is None:
                    break

                header = packet.header
                if header.messageType == MessageType.FILE_REQUEST:
                    try:
                        response: FileReq = JsonPayloadCodec.decode(packet.payload, FileReq)
                    except (ValueError, TypeError):
                        continue

                    try:
                        dest_path = self._safe_destination(response.file_name)
                    except ValueError:
                        reject = self.create_file_reject_packet(
                            header.senderID, response.file_id, ErrorCode(1003, "Invalid file name")
                        )
                        PacketIO.writePacket(connection, reject)
                        continue

                    with self.lock:
                        if response.file_id in self.active_transfer:
                            reject = self.create_file_reject_packet(
                                header.senderID, response.file_id, ErrorCode(1003, "Duplicate file ID")
                            )
                            PacketIO.writePacket(connection, reject)
                            continue

                        file_io = FileIO()
                        try:
                            file_io.open_destination(dest_path)
                        except OSError:
                            reject = self.create_file_reject_packet(
                                header.senderID, response.file_id, ErrorCode(3004, "File write failed")
                            )
                            PacketIO.writePacket(connection, reject)
                            continue

                        file_io.file_name = response.file_name
                        file_io.file_size = response.file_size
                        file_io.file_checksum = response.checksum

                        session = TransferSession(
                            file_id=response.file_id,
                            peer_id=header.senderID,
                            peer_udp_address=(connection.getpeername()[0], response.sender_udp_port),
                            file_io=file_io,
                            file_size=response.file_size,
                            total_chunk=response.total_chunks,
                            checksum=response.checksum,
                            tcp_conn=connection,
                        )
                        self.active_transfer[response.file_id] = session

                    try:
                        file_acp = self.create_file_accept_packet(
                            header.senderID,
                            response.file_id,
                            ProtocolConstants.BUFFER_SIZE_FOR_EACH_FILE,
                        )
                        PacketIO.writePacket(connection, file_acp)
                    except Exception:
                        self._finish_receiver_session(response.file_id, delete_file=True)
                        raise

                    if session.total_chunk == 0:
                        self._complete_receiver_transfer(session, header.senderID)

                elif header.messageType == MessageType.FILE_ACCEPTED:
                    try:
                        response: FileAccept = JsonPayloadCodec.decode(packet.payload, FileAccept)
                    except (ValueError, TypeError):
                        continue

                    threading.Thread(
                        target=self.file_transmission,
                        name="peer-file-sending",
                        daemon=True,
                        args=(header.senderID, response.file_id, response.buffer_size),
                    ).start()

                elif header.messageType == MessageType.FILE_REJECTED:
                    try:
                        response: FileReject = JsonPayloadCodec.decode(packet.payload, FileReject)
                    except (ValueError, TypeError):
                        continue

                    self._finish_sender_session(response.file_id)
                    if self.client.listener is not None:
                        self.client.listener.display_error(response.error_code, response.error_message)

                elif header.messageType == MessageType.FILE_DONE:
                    try:
                        response: FileDone = JsonPayloadCodec.decode(packet.payload, FileDone)
                    except (ValueError, TypeError):
                        continue

                    self._finish_sender_session(response.file_id)
                    print(f"\nDone sending file {response.file_id} to user ID: {header.senderID}")

                elif header.messageType == MessageType.ERROR_FILE:
                    try:
                        response: ErrorFile = JsonPayloadCodec.decode(packet.payload, ErrorFile)
                    except (ValueError, TypeError):
                        continue

                    self._finish_sender_session(response.file_id)
                    if self.client.listener is not None:
                        self.client.listener.display_error(response.error_code, response.error_message)

        except (OSError, EOFError) as error:
            if self.client.running:
                print(f"TCP error: {error}")
        finally:
            self.connection.remove_peer_connection(connection, peer_key)

    def _window_chunks(self, session: TransferSession) -> int:
        rwnd_chunks = session.rwnd // session.mss
        cwnd_chunks = max(1, session.cwnd // session.mss)
        window = min(session.sr_wnd, rwnd_chunks, cwnd_chunks)
        # Allow 1 probe chunk when nothing is in flight so a lost window-update ACK cannot deadlock
        if window == 0 and len(session.pending_chunks) == 0:
            return 1
        return window

    def _fill_window_locked(self, session: TransferSession, receiver: int, file_id: str) -> list[Packet]:
        packets: list[Packet] = []
        limit = min(session.base_chunk_index + self._window_chunks(session), session.total_chunk)
        while session.seq_num < limit and not session.done and self.client.running:
            chunk_data = session.file_io.read_chunk()
            seq = session.seq_num
            session.seq_num += 1
            packet = self.create_file_chunk_packet(receiver, file_id, chunk_data, seq_num=seq)
            key = (packet.header.streamID, seq)
            session.pending_chunks[key] = PendingChunk(seq, packet, time.monotonic())
            packets.append(packet)
            limit = min(session.base_chunk_index + self._window_chunks(session), session.total_chunk)
        return packets

    def file_transmission(self, receiver: int, file_id: str, buffer_size: int) -> None:
        with self.lock:
            session = self.active_transfer.get(file_id)
        if session is None or session.total_chunk == 0:
            return

        with session.cond:
            session.rwnd = buffer_size
            initial_packets = self._fill_window_locked(session, receiver, file_id)

        for packet in initial_packets:
            UdpPacketIO.sendPacket(self.connection.file_udp_socket, session.peer_udp_address, packet)

        threading.Thread(
            target=self.resend_file_chunks,
            name="resend-file-chunks",
            daemon=True,
            args=(file_id,),
        ).start()
        threading.Thread(
            target=self.track_pending_chunks,
            name="track-pending-chunks",
            daemon=True,
            args=(file_id, receiver),
        ).start()

    def track_pending_chunks(self, file_id: str, receiver: int) -> None:
        with self.lock:
            session = self.active_transfer.get(file_id)
        if session is None:
            return

        while self.client.running:
            packets_to_send: list[Packet] = []
            with session.cond:
                if session.done:
                    return

                for chunk in list(session.pending_chunks.values()):
                    if chunk.acked and not chunk.checked:
                        chunk.checked = True
                        if not chunk.resend:
                            if session.cwnd < session.ssthresh:
                                session.cwnd += session.mss
                            else:
                                session.cwnd += max(1, (session.mss * session.mss) // session.cwnd)
                            self.update_timeout_interval(file_id, chunk)

                advanced = True
                while advanced:
                    advanced = False
                    for key, chunk in list(session.pending_chunks.items()):
                        if chunk.acked and chunk.chunk_index == session.base_chunk_index:
                            session.base_chunk_index += 1
                            session.pending_chunks.pop(key, None)
                            advanced = True
                            break

                if session.base_chunk_index >= session.total_chunk:
                    session.done = True
                    session.cond.notify_all()
                    return

                packets_to_send = self._fill_window_locked(session, receiver, file_id)
                if not packets_to_send:
                    session.cond.wait(timeout=0.05)

            for packet in packets_to_send:
                try:
                    UdpPacketIO.sendPacket(self.connection.file_udp_socket, session.peer_udp_address, packet)
                except OSError:
                    return

    def resend_file_chunks(self, file_id: str) -> None:
        with self.lock:
            session = self.active_transfer.get(file_id)
            timeout = self.timeout_transfer.get(file_id)
        if session is None or timeout is None:
            return

        while self.client.running:
            packets_to_resend: list[Packet] = []
            timed_out = False
            with session.cond:
                if session.done:
                    return
                now = time.monotonic()
                for chunk in session.pending_chunks.values():
                    if not chunk.acked and now - chunk.sent_at >= timeout.timeout_interval:
                        if chunk.retries >= MAX_CHUNK_RETRIES:
                            timed_out = True
                            break
                        chunk.sent_at = now
                        chunk.retries += 1
                        chunk.resend = True
                        packets_to_resend.append(chunk.packet)

                if packets_to_resend and not timed_out:
                    session.ssthresh = max(2 * session.mss, session.cwnd // 2)
                    session.cwnd = session.mss

                if not timed_out and not packets_to_resend:
                    session.cond.wait(timeout=0.05)

            if timed_out:
                self._finish_sender_session(file_id)
                if self.client.listener is not None:
                    self.client.listener.display_error(3003, "Transfer timed out")
                return

            for packet in packets_to_resend:
                try:
                    UdpPacketIO.sendPacket(self.connection.file_udp_socket, session.peer_udp_address, packet)
                except OSError:
                    return

    def update_timeout_interval(self, file_id: str, chunk: PendingChunk) -> None:
        with self.lock:
            timeout = self.timeout_transfer.get(file_id)
        if timeout is None:
            return
        sample_rtt = time.monotonic() - chunk.sent_at
        if timeout.dev_rtt is None:
            timeout.dev_rtt = sample_rtt / 2
        else:
            timeout.dev_rtt = 0.75 * timeout.dev_rtt + 0.25 * abs(sample_rtt - timeout.estimated_rtt)
        if timeout.estimated_rtt is None:
            timeout.estimated_rtt = sample_rtt
        else:
            timeout.estimated_rtt = 0.875 * timeout.estimated_rtt + 0.125 * sample_rtt
        timeout.timeout_interval = max(1.0, timeout.estimated_rtt + 4 * timeout.dev_rtt)

    def _complete_receiver_transfer(self, session: TransferSession, sender_id: int) -> None:
        checksum_ok = session.file_io.verify_checksum(session.checksum)
        tcp_conn = session.tcp_conn
        if not checksum_ok:
            self._finish_receiver_session(session.file_id, delete_file=True)
            if tcp_conn is not None:
                file_error = self.create_file_error_packet(
                    sender_id, session.file_id, 3002, "File hash mismatch"
                )
                try:
                    PacketIO.writePacket(tcp_conn, file_error)
                except OSError:
                    pass
            return

        saved_path = session.file_io.destination_path
        self._finish_receiver_session(session.file_id, delete_file=False)
        if tcp_conn is not None:
            file_done = self.create_file_done_packet(sender_id, session.file_id)
            try:
                PacketIO.writePacket(tcp_conn, file_done)
            except OSError:
                pass
        print(f"\nDone receiving file {session.file_id} from user ID: {sender_id} (saved to {saved_path})")

    def peer_udp_receiving_loop(self) -> None:
        while self.client.running:
            try:
                received_packet = UdpPacketIO.receivePacket(self.connection.file_udp_socket)
                if received_packet is None:
                    continue

                packet = received_packet.packet
                source = received_packet.source
                header = packet.header

                if header.messageType == MessageType.FILE_CHUNK:
                    try:
                        file_chunk: FileChunk = FileChunkCodec.decode(packet.payload)
                    except (ValueError, TypeError):
                        continue

                    with self.lock:
                        session = self.active_transfer.get(file_chunk.file_id)

                    if session is None or session.peer_id != header.senderID or session.peer_udp_address != source:
                        continue

                    seq = header.sequenceNumber
                    max_win = ProtocolConstants.MAX_WINDOW_CHUNKS

                    if seq < session.expected_seq:
                        rwnd = max(0, (max_win - len(session.buffered_chunks)) * ProtocolConstants.MAX_CHUNK_DATA_SIZE)
                        ack = self.create_ack_packet(header.senderID, header.streamID, seq, rwnd)
                        UdpPacketIO.sendPacket(self.connection.file_udp_socket, source, ack)
                        continue

                    if seq >= session.expected_seq + max_win:
                        continue

                    if seq not in session.buffered_chunks:
                        session.buffered_chunks[seq] = file_chunk.payload_data

                    while session.expected_seq in session.buffered_chunks:
                        session.file_io.write_chunk(session.buffered_chunks.pop(session.expected_seq))
                        session.expected_seq += 1

                    rwnd = max(0, (max_win - len(session.buffered_chunks)) * ProtocolConstants.MAX_CHUNK_DATA_SIZE)
                    ack = self.create_ack_packet(header.senderID, header.streamID, seq, rwnd)
                    UdpPacketIO.sendPacket(self.connection.file_udp_socket, source, ack)

                    if session.expected_seq >= session.total_chunk:
                        self._complete_receiver_transfer(session, header.senderID)

                elif header.messageType == MessageType.ACK:
                    try:
                        response: ACK = JsonPayloadCodec.decode(packet.payload, ACK)
                    except (ValueError, TypeError):
                        continue

                    key = (response.get_ack_stream_id(), response.get_ack_seq_num())
                    with self.lock:
                        sessions = list(self.active_transfer.values())
                    for session in sessions:
                        if session.peer_id != header.senderID or session.peer_udp_address != source:
                            continue
                        with session.cond:
                            pending_chunk = session.pending_chunks.get(key)
                            if pending_chunk is not None:
                                pending_chunk.acked = True
                                session.rwnd = response.rwnd
                                session.cond.notify_all()

            except socket.timeout:
                continue
            except OSError as error:
                if self.client.running:
                    print(f"UDP error: {error}")
                continue

    def create_file_request_packet(
        self, receiver: int, file_path: str, peer_ip: str, peer_udp_port: int
    ) -> tuple[str, Packet]:
        if not self.client.authenticated:
            raise RuntimeError("You must login before sending a file")

        file_io = FileIO()
        try:
            file_io.open_source(file_path)
            file_io.calculate_hash()

            file_id = FileID.new_file_id()
            file_name = file_io.file_name
            file_size = file_io.file_size
            file_checksum = file_io.file_checksum
            total_chunk = (
                (file_size + ProtocolConstants.MAX_CHUNK_DATA_SIZE - 1)
                // ProtocolConstants.MAX_CHUNK_DATA_SIZE
            )

            file_req = FileReq(
                file_id, file_name, file_size, total_chunk, file_checksum, self.connection.get_file_udp_port()
            )
            payload = JsonPayloadCodec.encode(file_req)
            header = PacketHeader(
                ProtocolConstants.PROTOCOL_VERSION,
                MessageType.FILE_REQUEST,
                0,
                self.client.get_outgoing_stream(receiver),
                0,
                len(payload),
                self.client.id,
                receiver,
            )
            packet = Packet(header, payload)
        except Exception:
            file_io.close_source()
            raise

        with self.lock:
            self.active_transfer[file_id] = TransferSession(
                file_id=file_id,
                peer_id=receiver,
                peer_udp_address=(peer_ip, peer_udp_port),
                file_io=file_io,
                file_size=file_size,
                total_chunk=total_chunk,
                checksum=file_checksum,
            )
            self.timeout_transfer[file_id] = TimeoutPerTransfer()
        return file_id, packet

    def create_file_accept_packet(self, receiver: int, file_id: str, buffer_size: int) -> Packet:
        payload = JsonPayloadCodec.encode(FileAccept(file_id, buffer_size))
        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            MessageType.FILE_ACCEPTED,
            0,
            self.client.get_outgoing_stream(receiver),
            0,
            len(payload),
            self.client.id,
            receiver,
        )
        return Packet(header, payload)

    def create_file_reject_packet(self, receiver: int, file_id: str, error: ErrorCode) -> Packet:
        payload = JsonPayloadCodec.encode(FileReject(file_id, error.code, error.message))
        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            MessageType.FILE_REJECTED,
            0,
            self.client.get_outgoing_stream(receiver),
            0,
            len(payload),
            self.client.id,
            receiver,
        )
        return Packet(header, payload)

    def create_file_done_packet(self, receiver: int, file_id: str) -> Packet:
        payload = JsonPayloadCodec.encode(FileDone(file_id))
        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            MessageType.FILE_DONE,
            0,
            self.client.get_outgoing_stream(receiver),
            0,
            len(payload),
            self.client.id,
            receiver,
        )
        return Packet(header, payload)

    def create_file_error_packet(self, receiver: int, file_id: str, code: int, message: str) -> Packet:
        payload = JsonPayloadCodec.encode(ErrorFile(file_id, code, message))
        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            MessageType.ERROR_FILE,
            0,
            self.client.get_outgoing_stream(receiver),
            0,
            len(payload),
            self.client.id,
            receiver,
        )
        return Packet(header, payload)

    def create_file_chunk_packet(
        self, receiver: int, file_id: str, chunk_data: bytes, seq_num: int | None = None
    ) -> Packet:
        payload = FileChunkCodec.encode(FileChunk(file_id, chunk_data))
        if seq_num is None:
            seq_num = self.next_transfer_session_seq_num(file_id)
        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            MessageType.FILE_CHUNK,
            1,
            self.client.get_outgoing_stream(receiver),
            seq_num,
            len(payload),
            self.client.id,
            receiver,
        )
        return Packet(header, payload)

    def create_ack_packet(self, receiver: int, stream_id: int, seq_num: int, rwnd: int) -> Packet:
        payload = JsonPayloadCodec.encode(ACK(stream_id, seq_num, rwnd))
        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            MessageType.ACK,
            0,
            self.client.get_outgoing_stream(receiver),
            0,
            len(payload),
            self.client.id,
            receiver,
        )
        return Packet(header, payload)

    def next_transfer_session_seq_num(self, file_id: str) -> int:
        session = self.active_transfer[file_id]
        value = session.seq_num
        session.seq_num += 1
        return value
