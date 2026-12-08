"""What the runner (bulk.py) needs around it: the database URL and a connection to it, and one process's share of the
proxy list. The list is every local proxy sing-box listens on (127.1.x.1 ports), written before each run:

    python project.py    # writes vpn_proxies.txt
"""
import os
import random
import subprocess
import zlib
from pathlib import Path

import psycopg

DATABASE_URL = os.environ.get("DATABASE_URL", "host=/var/run/postgresql")  # by default the database named after the login
NO_WAIT = "-c synchronous_commit=off"  # a crash loses at most the last second of saves
PROXY_FILE = str(Path(__file__).resolve().parent / "vpn_proxies.txt")


def url():
    return DATABASE_URL


async def connect():
    """use it as "async with await connect() as conn" """
    return await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True, options=NO_WAIT)


def load_share(path, share, shares):
    """One process's share of a proxy list (a proxy a line), by a hash of each proxy: the same proxies whenever the list
    is read, so a refreshed list brings each process only what's new to it; in random order"""
    try:
        with open(path) as f:
            proxies = [line.split()[0] for line in f if line.strip()]
    except FileNotFoundError:
        return []
    random.shuffle(proxies)
    return [proxy for proxy in proxies if zlib.crc32(proxy.encode()) % shares == share]


def write_proxies(path=PROXY_FILE):
    """Every local proxy listening now, as socks5h://127.1.x.1:port, one a line; how many"""
    listening = subprocess.run(["ss", "-ltnH"], capture_output=True, text=True, check=True).stdout
    found = sorted({line.split()[3] for line in listening.splitlines() if line.split()[3].startswith("127.1.")})
    with open(path + ".tmp", "w") as out:
        out.writelines(f"socks5h://{address}\n" for address in found)
    os.replace(path + ".tmp", path)
    return len(found)


if __name__ == "__main__":
    print(f"{write_proxies():,} local proxies written to {PROXY_FILE}", flush=True)
