import argparse
import threading

from server.client_handler import ClientHandler
from server.tracker_server import TrackerServer


class TCPServer(TrackerServer):
    def __init__(self, host="0.0.0.0", port=8080, udp_port=5000,
                 account_file="data/python_accounts.json", **options):
        super().__init__(host, port, udp_port, account_file, **options)
        self._chat_handler = ClientHandler(self.handler, self.sessions, self.send_to_connection)

    def _handle_tcp(self, connection, source_ip, request):
        return self._chat_handler.handle_packet(connection, source_ip, request)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", "--tcp-port", type=int, default=8080)
    parser.add_argument("--udp-port", type=int, default=5000)
    parser.add_argument("--accounts", default="data/python_accounts.json")
    args = parser.parse_args()
    with TCPServer(args.host, args.port, args.udp_port, args.accounts) as server:
        print(f"Server TCP={server.tcp_port} UDP={server.udp_port}", flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
