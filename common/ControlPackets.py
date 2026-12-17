
from common.JsonPayloadCodec import JsonPayloadCodec
from common.Packet import Packet
from common.PacketHeader import PacketHeader
from common.ProtocolConstants import ProtocolConstants


class ControlPackets:

    @staticmethod
    def create(
        type: int | str,
        sequence: int,
        sender: int,
        receiver: int,
        value: object
    ) -> Packet:
        payload = JsonPayloadCodec.encode(value)
        message_type = type if isinstance(type, int) else int(type, 0)

        header = PacketHeader(
            ProtocolConstants.PROTOCOL_VERSION,
            message_type,
            0,
            0,
            sequence,
            len(payload),
            sender,
            receiver
        )

        return Packet(header, payload)
