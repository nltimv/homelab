#!/usr/bin/env python3
"""Check that a name serves a valid TLS certificate with time to spare.

Connects the way a browser would: resolves the name, sends it as SNI, and
verifies the chain against the system's trust store and the name against the
certificate. Used by playbooks/verify.yml for every network.yml `https` name.

    tools/tls_check.py semaphore.nltimv.net
    tools/tls_check.py pve-vms1.nltimv.net --port 8006 --min-days 21
"""

from __future__ import annotations

import argparse
import datetime
import socket
import ssl
import sys


def check(name: str, port: int, min_days: int, timeout: float) -> tuple[bool, str]:
    context = ssl.create_default_context()
    try:
        with socket.create_connection((name, port), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=name) as tls:
                cert = tls.getpeercert()
    except ssl.SSLCertVerificationError as error:
        return False, f"{name}:{port} certificate does not verify: {error.verify_message}"
    except (OSError, ssl.SSLError) as error:
        return False, f"{name}:{port} unreachable over TLS: {error}"

    expires = datetime.datetime.fromtimestamp(
        ssl.cert_time_to_seconds(cert["notAfter"]), tz=datetime.timezone.utc
    )
    days = (expires - datetime.datetime.now(tz=datetime.timezone.utc)).days
    issuer = dict(item[0] for item in cert["issuer"]).get("organizationName", "?")
    summary = f"{name}:{port} valid, issued by {issuer}, expires {expires:%Y-%m-%d} ({days} days)"
    if days < min_days:
        return False, f"{summary}: under {min_days} days left, so renewal or its deploy step is not working"
    return True, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("name")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--min-days", type=int, default=21)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args()
    ok, message = check(args.name, args.port, args.min_days, args.timeout)
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
