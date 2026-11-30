# Capture device temperatures over TCP

This receiver records a single device session on IPv4 loopback. Each UTF-8 record contains a device name, one TAB, a signed decimal temperature in millidegrees Celsius, and LF. The name must be nonempty and contain no ASCII control bytes. The temperature range is −273150 through 1000000 inclusive. A record may contain at most 256 bytes before LF. Clean EOF also terminates a final nonempty record.

From the repository root, build with the Mio 2.2.0 Full compiler on Apple Silicon macOS:

```sh
mio build examples/telemetry/receiver.mio -o "$PWD/receiver"
./receiver 18082 readings.tsv
```

With the Core compiler, pass the matching Bunko sources when building:

```sh
mio build examples/telemetry/receiver.mio --bunko-root "$PWD/bunko" -o "$PWD/receiver"
```

When the server prints `Ready`, send two readings and one malformed row from another terminal. The demo closes its write side after the final reading:

```sh
python3 - <<'PYTHON'
import socket
with socket.create_connection(("127.0.0.1", 18082)) as peer:
    peer.sendall("ラック\t24500\nbad\nrack-b\t23750".encode())
PYTHON
cat readings.tsv
```

The receiver prints `accepted=2`, `rejected=1`, and `sum_mC=48250`. The log contains the two accepted rows with a trailing LF on each. Opening the output after accepting a client replaces an existing file. Socket or file errors exit with status 1 and leave previously written data in place.

The receiver closes its listener after accepting one client. It reads in 64-byte blocks, retains at most 256 input bytes per line, and discards the rest of an oversized record up to LF or EOF. It stops on EOF or aborts at 65,536 bytes of session input. A silent connected device waits in a blocking read. The native example suite sends one-byte fragments, merged records, malformed UTF-8, an oversized record, and an unterminated final reading over loopback and checks the resulting file byte for byte:

```sh
python3 examples/check.py --mio mio --bunko-root "$PWD/bunko"
```
