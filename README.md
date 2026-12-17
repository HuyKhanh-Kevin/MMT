# MMT - Distributed Collaboration Application

## Requirements

- Python 3.10 or higher

## Running the Program

Open separate terminals for the server and each client. In every terminal, navigate to the project root directory and set `PYTHONPATH` to the current directory.

On Windows (PowerShell):
```powershell
cd path\to\MMT
$env:PYTHONPATH = "."
```

On Linux / macOS:
```bash
cd path/to/MMT
export PYTHONPATH=.
```

### 1. Start the Server

Run `server/tcp_server.py`:

```bash
python server/tcp_server.py --host 127.0.0.1 --port 8080 --udp-port 5000
```

Arguments:
- `--host`: Host address to bind (default: `0.0.0.0`)
- `--port` / `--tcp-port`: TCP port for client connections (default: `8080`)
- `--udp-port`: UDP port for presence and user list (default: `5000`)
- `--accounts`: Path to the account storage JSON file (default: `data/python_accounts.json`)

### 2. Start the Clients

Run `client/client_init.py` in a new terminal for each user:

```bash
python -m client.client_init --server-ip 127.0.0.1 --server-port 8080 --udp-port 5000
```

Arguments:
- `--server-ip`: IP address of the server
- `--server-port`: TCP port of the server (must match server `--port`)
- `--udp-port`: UDP port of the server (must match server `--udp-port`)

## Using the Client

#### 1. Signup and Login
#### 2. Features

After logging in, the main menu provides:
1. Online users list: Displays all currently online users along with their `ID`, `Username`, `Status`, `Ip`, `TCP port`, and `UDP port`.
2. Private chat: Enter the receiver's `ID` and your message.
3. Global chat: Enter a message to broadcast to all online users.
4. Send file: Transfer a file directly to another online peer.
5. Logout: Log out of the current session.

## File Transfer

To send a file to a different client:

1. Choose `1` (Online users list) to check the receiver's `ID`.
2. Choose `4` (Send file) and enter:
   - Receiver ID: Receiver's `ID` (peer IP, TCP port, and UDP port are resolved automatically)
   - File path: Full path to the file you want to send
3. The received file is saved in the receiver's `Downloads` folder.

## Running Tests

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```
