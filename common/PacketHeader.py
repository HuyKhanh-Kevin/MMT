
import struct
from dataclasses import dataclass
from typing import ClassVar


@dataclass(frozen=True)
class PacketHeader:
    version: int
    messageType: int
    flags: int
    streamID: int
    sequenceNumber: int
    payloadLength: int
    senderID: int
    receiverID: int

    SIZE: ClassVar[int] = 24
    FORMAT: ClassVar[str] = "!BBHIIIII"

    def __post_init__(self):
        fields = {
            "version": (self.version, 8),
            "messageType": (self.messageType, 8),
            "flags": (self.flags, 16),
            "streamID": (self.streamID, 32),
            "sequenceNumber": (self.sequenceNumber, 32),
            "payloadLength": (self.payloadLength, 32),
            "senderID": (self.senderID, 32),
            "receiverID": (self.receiverID, 32),
        }

        for name, (value, bits) in fields.items():
            if type(value) is not int or not 0 <= value < (1 << bits):
                raise ValueError(f"Invalid {name}: {value}")

    def __str__(self):
        return (
            f"PacketHeader{{ver={self.version}, "
            f"type=0x{self.messageType:02X}, "
            f"flags=0x{self.flags:04X}, "
            f"stream={self.streamID}, "
            f"seq={self.sequenceNumber}, "
            f"sender={self.senderID}, "
            f"receiver={self.receiverID}, "
            f"payloadLen={self.payloadLength}}}"
        )
