from client.AccountClient import AccountRequestError
from client.Client import Client
from client.client_listener import Listener
from common.payload.UserInfo import UserInfo


class Console(Listener):
    def __init__(self, client: Client):
        self.client = client

    def display_menu(self):
        print("Choose one of the options")
        if not self.client.authenticated:
            print("1. Signup")
            print("2. Login")
            print("3. Exit")
        else:
            print("1. Online users list")
            print("2. Private chat")
            print("3. Global chat")
            print("4. Send file")
            print("5. Logout")

    def start_sending(self):
        while self.client.running:
            self.display_menu()
            command = input("Choose one of the options: ").strip()
            if not self.client.running:
                break
            try:
                if self.client.authenticated:
                    if command == "1":
                        self.client.request_user_list()
                    elif command == "2":
                        receiver = int(input("Enter receiver ID: ").strip())
                        message = input("Enter message: ")
                        self.client.send_private_chat(receiver, message)
                    elif command == "3":
                        message = input("Enter message: ")
                        self.client.send_global_chat(message)
                    elif command == "4":
                        receiver = int(input("Enter receiver ID: ").strip())
                        file_path = input("Enter file path: ").strip().strip('"')
                        endpoint = self.client.peer_endpoint(receiver)
                        peer_ip, peer_tcp_port = endpoint.tcp
                        _, peer_udp_port = endpoint.file_udp
                        file_id, packet = self.client.file_transfer.create_file_request_packet(
                            receiver, file_path, peer_ip, peer_udp_port
                        )
                        print(f"Sending file (ID: {file_id}) to {endpoint.username} ({peer_ip}:{peer_tcp_port})...")
                        self.client.file_transfer.peer_tcp_sending(peer_ip, peer_tcp_port, packet)
                    elif command == "5":
                        self.client.logout()
                    else:
                        print("Invalid option")
                else:
                    if command == "1":
                        username = input("Enter username: ").strip()
                        password = input("Enter password: ")
                        self.client.signup(username, password)
                    elif command == "2":
                        username = input("Enter username: ").strip()
                        password = input("Enter password: ")
                        self.client.login(username, password)
                    elif command == "3":
                        self.client.exit_program()
                    else:
                        print("Invalid option")
            except AccountRequestError as error:
                self.display_error(error.code, error.reason)
            except ValueError as error:
                print(f"Invalid input: {error}")
            except OSError as error:
                print(f"Error: {error}")

    def display_user_list(self, users: list[UserInfo]) -> None:
        for user in users:
            print(
                f"Id: {user.user_id} | Username: {user.username} | Status: {user.status} "
                f"| Ip: {user.ip} | TCP port: {user.tcp_port} | UDP port: {user.file_udp_port}"
            )

    def display_message(self, sender_id, message) -> None:
        print(f"Id: {sender_id} | Message: {message}")

    def display_signup_response(self, status, reason) -> None:
        if status == "success":
            print("Signup successful")
        else:
            print(f"Signup failed with reason: {reason}")

    def display_login_response(self, status, reason) -> None:
        if status == "success":
            print("Login successful")
        else:
            print(f"Login failed with reason: {reason}")

    def display_logout_response(self, status) -> None:
        print(f"Logout {status}")

    def display_error(self, code, message) -> None:
        print(f"Code: {code} | Message: {message}")

    def display_presence(self, update) -> None:
        print(f"{update.username}: {update.status}")
