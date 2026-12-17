import socket
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from file_transmission.file_transfer import FileTransfer


class FileConnection:
    def __init__(self):
        peer_tcp_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        file_udp_socket = None
        self.file_transfer = None
        try:
            peer_tcp_socket.bind(("0.0.0.0", 0))
            peer_tcp_socket.listen(10)
            peer_tcp_socket.settimeout(1.0)

            file_udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            file_udp_socket.bind(("0.0.0.0", 0))
            file_udp_socket.settimeout(1.0)
        except OSError:
            try:
                if file_udp_socket is not None:
                    file_udp_socket.close()
            finally:
                peer_tcp_socket.close()
            raise

        self.peer_tcp_socket = peer_tcp_socket
        self.file_udp_socket = file_udp_socket
        self.stop_event = threading.Event()
        # Key outbound sockets by (ip, port) so multiple peers on localhost never collide
        self.peer_tcp_connections: dict[tuple[str, int], socket.socket] = {}
        self._accepted_connections: set[socket.socket] = set()
        self.lock = threading.Lock()

    def set_file_transfer(self, file_transfer: "FileTransfer"):
        self.file_transfer = file_transfer

    def start_accepting(self) -> None:
        threading.Thread(target=self.peer_accept, name="peer-listener", daemon=True).start()

    def peer_accept(self) -> None:
        while not self.stop_event.is_set():
            try:
                connection, address = self.peer_tcp_socket.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop_event.is_set():
                    break
                raise

            with self.lock:
                if self.stop_event.is_set():
                    connection.close()
                    return
                self._accepted_connections.add(connection)
            threading.Thread(
                target=self.file_transfer.peer_tcp_receiving_loop,
                args=(connection, None),
                name=f"peer-tcp-in-{address[0]}:{address[1]}",
                daemon=True,
            ).start()

    def connect_peer(self, peer_ip: str, peer_tcp_port: int) -> socket.socket:
        key = (peer_ip, peer_tcp_port)
        with self.lock:
            existing = self.peer_tcp_connections.get(key)
            if existing is not None:
                return existing

        tmp_connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            tmp_connection.connect(key)
        except OSError:
            tmp_connection.close()
            raise

        with self.lock:
            if self.stop_event.is_set():
                tmp_connection.close()
                raise OSError("FileConnection is closed")
            existing = self.peer_tcp_connections.get(key)
            if existing is not None:
                tmp_connection.close()
                return existing
            self.peer_tcp_connections[key] = tmp_connection

        threading.Thread(
            target=self.file_transfer.peer_tcp_receiving_loop,
            args=(tmp_connection, key),
            name=f"peer-tcp-out-{peer_ip}:{peer_tcp_port}",
            daemon=True,
        ).start()
        return tmp_connection

    def get_peer_tcp_port(self) -> int:
        return self.peer_tcp_socket.getsockname()[1]

    def get_file_udp_port(self) -> int:
        return self.file_udp_socket.getsockname()[1]

    def get_peer_tcp_connection(self, peer_ip: str, peer_tcp_port: int) -> socket.socket | None:
        with self.lock:
            return self.peer_tcp_connections.get((peer_ip, peer_tcp_port))

    def remove_peer_connection(
        self, connection: socket.socket, peer_key: tuple[str, int] | None = None
    ) -> None:
        if connection is None:
            return
        with self.lock:
            if peer_key is not None and self.peer_tcp_connections.get(peer_key) is connection:
                self.peer_tcp_connections.pop(peer_key, None)
            self._accepted_connections.discard(connection)
        try:
            connection.close()
        except OSError:
            pass

    def close_connection(self) -> None:
        self.stop_event.set()
        try:
            self.file_udp_socket.close()
        except OSError:
            pass

        with self.lock:
            sockets = list(self.peer_tcp_connections.values()) + list(self._accepted_connections)
            self.peer_tcp_connections.clear()
            self._accepted_connections.clear()

        for connection in sockets:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass

        try:
            self.peer_tcp_socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.peer_tcp_socket.close()
        except OSError:
            pass
