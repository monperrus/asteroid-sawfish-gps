#!/usr/bin/env python3
"""Log what clients and shd say on one of shd's sockets (debugging, root).

    shd-proxy.py SECONDS LOGFILE [SOCKET]      SOCKET: shdgpsdata (default), shdctl, ...

Moves shd's listening socket /dev/socket/SOCKET to SOCKET.real, listens on
SOCKET itself, forwards every connection both ways and logs each chunk as
`<direction> <len> <hex>`; restores the original path on exit, whatever
happens. Start it, then run the HAL (gps-smoketest) within SECONDS.
"""

from __future__ import annotations

import os
import select
import socket
import sys
import time



def main() -> int:
    secs, logfile = float(sys.argv[1]), sys.argv[2]
    path = "/dev/socket/" + (sys.argv[3] if len(sys.argv) > 3 else "shdgpsdata")
    real = path + ".real"
    os.rename(path, real)
    try:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        os.chmod(path, 0o700)
        srv.listen(4)
        pairs: dict[socket.socket, tuple[socket.socket, str]] = {}
        end = time.monotonic() + secs
        with open(logfile, "w") as log:
            while time.monotonic() < end:
                r, _, _ = select.select([srv, *pairs], [], [], 0.5)
                for s in r:
                    if s is srv:
                        c, _ = srv.accept()
                        u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        u.connect(real)
                        pairs[c] = (u, "cli>shd")
                        pairs[u] = (c, "shd>cli")
                        log.write(f"{time.monotonic():.3f} connect\n")
                        continue
                    data = s.recv(65536)
                    peer, direction = pairs[s]
                    if not data:
                        log.write(f"{time.monotonic():.3f} {direction} close\n")
                        peer.close()
                        s.close()
                        pairs.pop(peer, None)
                        pairs.pop(s, None)
                        continue
                    log.write(f"{time.monotonic():.3f} {direction} {len(data)} {data.hex()}\n")
                    log.flush()
                    peer.sendall(data)
    finally:
        try:
            os.unlink(path)
        finally:
            os.rename(real, path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
