from common.JsonPayloadCodec import JsonPayloadCodec
from common.MessageType import MessageType
from common.payload.ChatMessage import ChatMessage


class ClientHandler:
    def __init__(self, account_handler, sessions, send_to_connection):
        self.account_handler = account_handler
        self.sessions = sessions
        self._send = send_to_connection

    def handle_packet(self, connection, source_ip, packet):
        if packet.header.messageType != MessageType.CHAT_MESSAGE:
            return self.account_handler.handle_tcp(connection, source_ip, packet)

        sender_id = self.sessions.user_id_for_connection(connection)
        if sender_id is None or packet.header.senderID != sender_id:
            return self.account_handler.error(packet, 1004, "UNAUTHENTICATED")

        # Validate chat payload before relaying so bad JSON cannot disconnect recipients
        try:
            JsonPayloadCodec.decode(packet.payload, ChatMessage)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            return self.account_handler.error(packet, 1003, "INVALID_PAYLOAD")

        receiver_id = packet.header.receiverID
        if receiver_id == 0:
            for target_conn in self.sessions.online_connections(exclude_user_id=sender_id):
                self._send(target_conn, packet)
            return None

        target_conn = self.sessions.connection_for_user(receiver_id)
        if target_conn is None:
            return self.account_handler.error(packet, 2001, "RECIPIENT_OFFLINE")
        self._send(target_conn, packet)
        return None
