class ProtocolConstants:
    """Protocol-wide limits. Keep consistent across client and server."""

    PROTOCOL_VERSION = 2

    HEADER_SIZE = 24
    MAX_JSON_PAYLOAD_SIZE = 1100
    MAX_TEXT_SIZE = 1000

    MAX_CHUNK_DATA_SIZE = 1024
    CHUNK_METADATA_SIZE = 20

    MAX_PACKET_SIZE = 1200

    MAX_WINDOW_CHUNKS = 10
    BUFFER_SIZE_FOR_EACH_FILE = MAX_WINDOW_CHUNKS * MAX_CHUNK_DATA_SIZE
