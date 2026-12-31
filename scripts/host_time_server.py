#!/usr/bin/env python3
"""An SNTP server on port 123 of every address of this machine, until it is killed.

For scripts/hostcheck.sh: the application looks up its time server's name at start and asks it for the time, and
in the private network namespace that run has there is no Internet to answer. The namespace's DNS is told to
answer that name with the namespace's own end of the link (net_ns.py --name), and this answers there.

Port 123 is a privileged one: inside the namespace the caller is its root. Not for a run against a board - a
board's time server is the network's, and its suite serves the test's own on a port it chose (test_servers.py).
"""
import signal
import sys

import test_servers


def main():
    try:
        server = test_servers.SntpServer(('0.0.0.0', 123))
    except OSError as error:
        print(f'host_time_server: port 123: {error}', file=sys.stderr)
        return 1
    with server:
        print('host_time_server: answering on port 123', flush=True)
        signal.sigwait({signal.SIGTERM, signal.SIGINT})
    return 0


if __name__ == '__main__':
    sys.exit(main())
