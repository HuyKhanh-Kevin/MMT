import itertools
import threading

from client.AccountClient import AccountClient
from common.JsonPayloadCodec import JsonPayloadCodec
from common.MessageType import MessageType
from common.Packet import Packet
from common.PacketHeader import PacketHeader
from common.PacketIO import PacketIO
from common.ProtocolConstants import ProtocolConstants
from common.payload.ChatMessage import ChatMessage
from common.payload.ErrorPayload import ErrorPayload


class Client(AccountClient):
    def __init__(self, server_ip, server_port, udp_port, peer_tcp_port, file_udp_port):
        self.listener = None
        self.file_transfer = None
        self._stream_lock = threading.Lock()
        self._outgoing_streams = {}
        self._stream_ids = itertools.count(1)
        super().__init__(server_ip, server_port, udp_port, peer_tcp_port, file_udp_port)
        self.on_presence(self._display_presence)

    @property
    def id(self):
        return self.user_id

    @property
    def authenticated(self):
        return self.is_authenticated

    @property
    def running(self):
        return self.is_connected

    def set_listener(self, listener):
        self.listener = listener

    def set_file_transfer(self, file_transfer):
        self.file_transfer = file_transfer

    def _display_presence(self, update):
        self._notify("display_presence", update)

    def _notify(self, method, *args):
        if self.listener is None:
            return
        try:
            getattr(self.listener, method)(*args)
        except Exception:
            pass

    def close_connection(self):
        self.close()

    def exit_program(self):
        self.close()

    def signup(self, username, password):
        response = super().signup(username, password)
        self._notify("display_signup_response", response.status, response.reason)
        return response

    def login(self, username, password):
        response = super().login(username, password)
        self._notify("display_login_response", response.status, response.reason)
        return response

    def logout(self):
        super().logout()
        self._notify("display_logout_response", "success")

    def request_user_list(self):
        users = self.online_users()
        self._notify("display_user_list", list(users))
        return users

    def get_outgoing_stream(self, receiver_id):
        with self._stream_lock:
            if receiver_id not in self._outgoing_streams:
                value = next(self._stream_ids)
                if value > 0xFFFFFFFF:
                    raise OverflowError("Stream IDs exhausted")
                self._outgoing_streams[receiver_id] = value
            return self._outgoing_streams[receiver_id]

    def send_private_chat(self, receiver_id, text):
        current = self._require_login()
        payload = JsonPayloadCodec.encode(ChatMessage(text))
        packet = Packet(
            PacketHeader(
                ProtocolConstants.PROTOCOL_VERSION,
                MessageType.CHAT_MESSAGE,
                0,
                self.get_outgoing_stream(receiver_id),
                self._next_sequence(),
                len(payload),
                current.user_id,
                receiver_id,
            ),
            payload,
        )
        with self._tcp_send_lock:
            PacketIO.writePacket(self._tcp, packet)

    def send_global_chat(self, text):
        self.send_private_chat(0, text)

    def _handle_application_packet(self, packet):
        h = packet.header
        if h.messageType == MessageType.CHAT_MESSAGE:
            # Drop malformed or misdirected chat packets instead of closing the client socket
            try:
                if not self.is_authenticated or h.receiverID not in (0, self.user_id):
                    return True
                body = JsonPayloadCodec.decode(packet.payload, ChatMessage)
            except (ValueError, TypeError, UnicodeError, RecursionError):
                return True
            self._queue_callback(self._notify, "display_message", h.senderID, body.text)
            return True
        if h.messageType == MessageType.ERROR:
            try:
                body = JsonPayloadCodec.decode(packet.payload, ErrorPayload)
            except (ValueError, TypeError, UnicodeError, RecursionError):
                return True
            if h.streamID == 0 and body.related_stream_id == 0:
                return False
            if h.senderID == 0 and h.receiverID == self.user_id:
                self._queue_callback(self._notify, "display_error", body.error_code, body.error_message)
            return True
        return False
