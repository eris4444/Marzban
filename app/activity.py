"""User activity log (USER_ACTIVITY_LOG): per user, hourly upload/download, the sites and
addresses connected to, the IPs connected from, and the apps that fetched the subscription.

Everything lives in its own SQLite file (USER_ACTIVITY_DB), so the panel's database never
changes; new counts are written every minute and rows older than USER_ACTIVITY_DAYS are deleted
every hour (the API never shows rows past the retention either). Sites and IPs come from the
access log lines Xray already prints (main core and nodes, the same stream as the dashboard's
log viewer); nothing is written to disk but the hourly counts.
"""
import ipaddress
import logging
import re
import sqlite3
import threading
import time
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

from config import USER_ACTIVITY_DAYS, USER_ACTIVITY_DB, USER_ACTIVITY_LOG

logger = logging.getLogger("uvicorn.error")

ENABLED = USER_ACTIVITY_LOG
MAIN_CORE = 0  # node_id used for the panel's own core

_lock = threading.Lock()
_traffic: Dict[Tuple[str, int, int], list] = defaultdict(lambda: [0, 0])       # (hour, uid, node) -> [up, down]
_sites: Dict[Tuple[str, int, int, str], int] = defaultdict(int)               # (hour, uid, node, host) -> connections
_ips: Dict[Tuple[int, str, int], list] = {}                                   # (uid, ip, node) -> [first, last, connections]
_clients: Dict[Tuple[int, str, str], list] = {}                               # (uid, ua, ip) -> [first, last, count]
_calls: Dict[Tuple[str, int, int, str, int], list] = {}                    # (slot, uid, node, host, port) -> [conns, first, last]
_call_traffic: Dict[Tuple[str, int], list] = {}                              # (time, node) -> [up, down] of the calls outbound
_bursts: Dict[Tuple[int, int], list] = {}                                    # (uid, node) -> [first, last, lines, saved]
_call_starts: list = []                                                      # (uid, node, time) a call was set up
_recent: Dict[int, Dict[str, list]] = defaultdict(dict)                      # uid -> host -> [last, connections] (memory only)
NOW_MINUTES = 5    # "using right now" = seen in the last minutes
RECENT_KEEP = 10   # minutes kept in memory for that

SCHEMA = """
CREATE TABLE IF NOT EXISTS traffic (hour TEXT, user_id INTEGER, node_id INTEGER, up INTEGER, down INTEGER,
    PRIMARY KEY (hour, user_id, node_id));
CREATE TABLE IF NOT EXISTS sites (hour TEXT, user_id INTEGER, node_id INTEGER, host TEXT, conns INTEGER,
    PRIMARY KEY (hour, user_id, node_id, host));
CREATE TABLE IF NOT EXISTS ips (user_id INTEGER, ip TEXT, node_id INTEGER, first_seen TEXT, last_seen TEXT,
    conns INTEGER, PRIMARY KEY (user_id, ip, node_id));
CREATE TABLE IF NOT EXISTS clients (user_id INTEGER, user_agent TEXT, ip TEXT, first_seen TEXT, last_seen TEXT,
    count INTEGER, PRIMARY KEY (user_id, user_agent, ip));
CREATE TABLE IF NOT EXISTS names (ip TEXT PRIMARY KEY, name TEXT, checked TEXT);
CREATE TABLE IF NOT EXISTS calls (slot TEXT, user_id INTEGER, node_id INTEGER, host TEXT, port INTEGER,
    conns INTEGER, PRIMARY KEY (slot, user_id, node_id, host, port));
CREATE INDEX IF NOT EXISTS sites_user ON sites (user_id, hour);
CREATE INDEX IF NOT EXISTS calls_user ON calls (user_id, slot);
CREATE TABLE IF NOT EXISTS call_starts (user_id INTEGER, node_id INTEGER, ts TEXT,
    PRIMARY KEY (user_id, node_id, ts));
CREATE TABLE IF NOT EXISTS call_traffic (ts TEXT, node_id INTEGER, up INTEGER, down INTEGER, PRIMARY KEY (ts, node_id));
CREATE INDEX IF NOT EXISTS traffic_user ON traffic (user_id, hour);
"""

# 2026/12/17 13:00:01.123456 from 1.2.3.4:5555 accepted tcp:www.google.com:443 [VLESS_WS_443 >> DIRECT] email: 13.bob
ACCESS_RE = re.compile(
    r"\bfrom (?:(?:tcp|udp):)?(?P<src>\S+) accepted "
    r"(?:(?P<proto>tcp|udp):)?(?P<dst>\S+) \[[^\]]*\] email: (?P<uid>\d+)\."
)


def _now() -> datetime:
    return datetime.utcnow()


def _hour(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:00")


CALL_SLOT = 5  # minutes


def _slot(dt: datetime) -> str:
    return dt.replace(minute=dt.minute - dt.minute % CALL_SLOT).strftime("%Y-%m-%d %H:%M")


def _split_host_port(value: str) -> Tuple[str, str]:
    """'1.2.3.4:55' / '[2001:db8::1]:443' / 'example.com:443' -> (host, port)."""
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        return host, rest.lstrip(":")
    host, sep, port = value.rpartition(":")
    if not sep:
        return value, ""
    if ":" in host:  # bare IPv6 without brackets
        return value, ""
    return host, port


def parse_access_line(line: str) -> Optional[dict]:
    m = ACCESS_RE.search(line)
    if not m:
        return None
    src, _ = _split_host_port(m.group("src"))
    dst, port = _split_host_port(m.group("dst"))
    return {"uid": int(m.group("uid")), "ip": src, "host": dst.lower().rstrip("."), "port": port,
            "proto": m.group("proto") or "tcp"}


def add_access_lines(node_id: int, text: str, now: Optional[datetime] = None):
    """Feed raw log text (one or many lines) from one core."""
    now = now or _now()
    hour, stamp, slot = _hour(now), now.isoformat(timespec="seconds"), _slot(now)
    with _lock:
        for line in text.splitlines():
            if " accepted " not in line:
                continue
            item = parse_access_line(line)
            if not item:
                continue
            uid = item["uid"]
            if item["host"]:
                _sites[(hour, uid, node_id, item["host"])] += 1
                recent = _recent[uid].get(item["host"])
                if recent:
                    recent[0] = now
                    recent[1] += 1
                else:
                    _recent[uid][item["host"]] = [now, 1]
                port = int(item["port"]) if item["port"].isdigit() else 0
                if item["proto"] == "udp" and is_call_candidate(item["host"], port):
                    rec = _calls.get((slot, uid, node_id, item["host"], port))
                    if rec:
                        rec[0] += 1
                        rec[2] = stamp
                    else:
                        _calls[(slot, uid, node_id, item["host"], port)] = [1, stamp, stamp]
                    _note_burst(uid, node_id, now)
            if item["ip"]:
                key = (uid, item["ip"], node_id)
                rec = _ips.get(key)
                if rec:
                    rec[1] = stamp
                    rec[2] += 1
                else:
                    _ips[key] = [stamp, stamp, 1]


BURST_GAP = 20     # seconds between call lines of one burst
BURST_LINES = 3    # a call setup opens several flows (relays and pings) within seconds


def _note_burst(uid: int, node_id: int, now: datetime):
    """A new call shows up as a burst of new UDP flows to call servers; a call going on only
    opens one now and then. Bursts mark where one call ends and the next begins. (Under _lock.)"""
    burst = _bursts.get((uid, node_id))
    if burst and (now - burst[1]).total_seconds() <= BURST_GAP:
        burst[1] = now
        burst[2] += 1
    else:
        burst = _bursts[(uid, node_id)] = [now, now, 1, False]
    if burst[2] >= BURST_LINES and not burst[3]:
        burst[3] = True
        _call_starts.append((uid, node_id, burst[0].isoformat(timespec="seconds")))


def add_traffic(links_by_node: dict, now: Optional[datetime] = None):
    """links_by_node: {node_id or None: {uid: [up, down]}} (real bytes, no coefficient)."""
    hour = _hour(now or _now())
    with _lock:
        for node_id, links in links_by_node.items():
            for uid, (up, down) in links.items():
                if up or down:
                    rec = _traffic[(hour, int(uid), node_id or MAIN_CORE)]
                    rec[0] += up
                    rec[1] += down


def client_ip(request) -> str:
    headers = request.headers
    for name in ("cf-connecting-ip", "ar-real-ip", "x-real-ip"):
        if headers.get(name):
            return headers[name].strip()
    if headers.get("x-forwarded-for"):
        return headers["x-forwarded-for"].split(",")[0].strip()
    return request.client.host if request.client else ""


def add_sub_fetch(user_id: int, user_agent: str, ip: str, now: Optional[datetime] = None):
    if not ENABLED:
        return
    stamp = (now or _now()).isoformat(timespec="seconds")
    key = (int(user_id), (user_agent or "")[:300], ip or "")
    with _lock:
        rec = _clients.get(key)
        if rec:
            rec[1] = stamp
            rec[2] += 1
        else:
            _clients[key] = [stamp, stamp, 1]


def connect(path: str = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or USER_ACTIVITY_DB, timeout=15, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
    for column in ("first_seen", "last_seen"):  # added after the first release of calls
        if column not in columns:
            conn.execute(f"ALTER TABLE calls ADD COLUMN {column} TEXT")
    return conn


def add_call_traffic(node_id, up: int, down: int, now: Optional[datetime] = None):
    """Bytes of the calls outbound on one core since the last read (record_node_usages)."""
    if not (up or down):
        return
    key = ((now or _now()).isoformat(timespec="seconds"), node_id or MAIN_CORE)
    with _lock:
        rec = _call_traffic.setdefault(key, [0, 0])
        rec[0] += up
        rec[1] += down


def flush(path: str = None, now: Optional[datetime] = None, purge: bool = False):
    """Write what was gathered since the last flush; with `purge` also delete rows past the retention."""
    with _lock:
        traffic, sites, ips, clients = dict(_traffic), dict(_sites), dict(_ips), dict(_clients)
        calls, call_traffic, call_starts = dict(_calls), dict(_call_traffic), list(_call_starts)
        _traffic.clear(), _sites.clear(), _ips.clear(), _clients.clear(), _calls.clear(), _call_traffic.clear()
        _call_starts.clear()
        now = now or _now()
        old = now - timedelta(minutes=RECENT_KEEP)
        for uid in list(_recent):
            hosts = _recent[uid]
            for host in [h for h, v in hosts.items() if v[0] < old]:
                del hosts[host]
            if not hosts:
                del _recent[uid]
    cutoff = now - timedelta(days=USER_ACTIVITY_DAYS)
    conn = connect(path)
    try:
        with conn:
            conn.executemany(
                "INSERT INTO traffic VALUES (?,?,?,?,?) ON CONFLICT(hour, user_id, node_id) "
                "DO UPDATE SET up = up + excluded.up, down = down + excluded.down",
                [(h, u, n, v[0], v[1]) for (h, u, n), v in traffic.items()])
            conn.executemany(
                "INSERT INTO sites VALUES (?,?,?,?,?) ON CONFLICT(hour, user_id, node_id, host) "
                "DO UPDATE SET conns = conns + excluded.conns",
                [(h, u, n, s, c) for (h, u, n, s), c in sites.items()])
            conn.executemany(
                "INSERT INTO ips VALUES (?,?,?,?,?,?) ON CONFLICT(user_id, ip, node_id) "
                "DO UPDATE SET last_seen = excluded.last_seen, conns = conns + excluded.conns",
                [(u, i, n, v[0], v[1], v[2]) for (u, i, n), v in ips.items()])
            conn.executemany(
                "INSERT INTO clients VALUES (?,?,?,?,?,?) ON CONFLICT(user_id, user_agent, ip) "
                "DO UPDATE SET last_seen = excluded.last_seen, count = count + excluded.count",
                [(u, a, i, v[0], v[1], v[2]) for (u, a, i), v in clients.items()])
            conn.executemany(
                "INSERT INTO calls (slot, user_id, node_id, host, port, conns, first_seen, last_seen) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(slot, user_id, node_id, host, port) "
                "DO UPDATE SET conns = conns + excluded.conns, last_seen = excluded.last_seen, "
                "first_seen = COALESCE(first_seen, excluded.first_seen)",
                [(sl, u, n, h, po, v[0], v[1], v[2]) for (sl, u, n, h, po), v in calls.items()])
            conn.executemany("INSERT OR IGNORE INTO call_starts VALUES (?,?,?)", call_starts)
            conn.executemany(
                "INSERT INTO call_traffic VALUES (?,?,?,?) ON CONFLICT(ts, node_id) "
                "DO UPDATE SET up = up + excluded.up, down = down + excluded.down",
                [(t, n, v[0], v[1]) for (t, n), v in call_traffic.items()])
            if purge:
                conn.execute("DELETE FROM traffic WHERE hour < ?", (_hour(cutoff),))
                conn.execute("DELETE FROM sites WHERE hour < ?", (_hour(cutoff),))
                conn.execute("DELETE FROM ips WHERE last_seen < ?", (cutoff.isoformat(timespec="seconds"),))
                conn.execute("DELETE FROM clients WHERE last_seen < ?", (cutoff.isoformat(timespec="seconds"),))
                conn.execute("DELETE FROM names WHERE checked < ?", (cutoff.isoformat(timespec="seconds"),))
                conn.execute("DELETE FROM calls WHERE slot < ?", (_slot(cutoff),))
                conn.execute("DELETE FROM call_traffic WHERE ts < ?", (cutoff.isoformat(timespec="seconds"),))
                conn.execute("DELETE FROM call_starts WHERE ts < ?", (cutoff.isoformat(timespec="seconds"),))
                old = now - timedelta(minutes=10)
                with _lock:
                    for key in [k for k, b in _bursts.items() if b[1] < old]:
                        del _bursts[key]
    finally:
        conn.close()


def delete_user(user_id: int, path: str = None):
    """Forget a deleted user's activity, so a later user with the same id starts clean."""
    with _lock:
        _recent.pop(user_id, None)
        for key in [k for k in _bursts if k[0] == user_id]:
            del _bursts[key]
        _call_starts[:] = [x for x in _call_starts if x[0] != user_id]
        for store in (_traffic, _sites, _calls):
            for key in [k for k in store if k[1] == user_id]:
                del store[key]
        for store in (_ips, _clients):
            for key in [k for k in store if k[0] == user_id]:
                del store[key]
    conn = connect(path)
    try:
        with conn:
            for table in ("traffic", "sites", "ips", "clients", "calls", "call_starts"):
                conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    finally:
        conn.close()


# --- IP address -> the service it belongs to ------------------------------------------------
# Many apps (V2Box and others in TUN mode) send IPs instead of names, so known ranges get a label.

_OWNERS = {
    # shared by Instagram, WhatsApp, Messenger and Facebook: the address alone does not say which app
    "Meta (shared servers)": [
        "31.13.24.0/21", "31.13.64.0/18", "45.64.40.0/22", "57.144.0.0/14", "66.220.144.0/20",
        "69.63.176.0/20", "69.171.224.0/19", "74.119.76.0/22", "102.132.96.0/20", "103.4.96.0/22",
        "129.134.0.0/16", "147.75.208.0/20", "157.240.0.0/16", "163.70.128.0/17", "173.252.64.0/18",
        "179.60.192.0/22", "185.60.216.0/22", "185.89.216.0/22", "204.15.20.0/22",
        "2a03:2880::/32", "2620:0:1c00::/40"],
    "Telegram": [
        "91.105.192.0/23", "91.108.4.0/22", "91.108.8.0/21", "91.108.16.0/21", "91.108.56.0/22",
        "95.161.64.0/20", "149.154.160.0/20", "185.76.151.0/24", "2001:67c:4e8::/48", "2001:b28:f23c::/46"],
    "Google / YouTube": [
        "8.8.4.0/24", "8.8.8.0/24", "64.233.160.0/19", "66.102.0.0/20", "66.249.64.0/19", "74.125.0.0/16",
        "108.177.0.0/17", "142.250.0.0/15", "172.217.0.0/16", "172.253.0.0/16", "173.194.0.0/16",
        "209.85.128.0/17", "216.58.192.0/19", "216.239.32.0/19",
        "2001:4860::/32", "2404:6800::/32", "2607:f8b0::/32", "2a00:1450::/32"],
    "Cloudflare DNS (1.1.1.1)": ["1.0.0.0/24", "1.1.1.0/24", "2606:4700:4700::/48"],
    # a site that hides behind Cloudflare: the address does not say which one
    "Site behind Cloudflare": [
        "104.16.0.0/13", "104.24.0.0/14", "162.158.0.0/15", "172.64.0.0/13",
        "188.114.96.0/20", "2606:4700::/32", "2803:f800::/32"],
    "Apple": ["17.0.0.0/8", "2620:149::/32", "2a01:b740::/32"],
    "Microsoft / Azure": ["13.64.0.0/11", "20.0.0.0/8", "40.64.0.0/10", "52.96.0.0/12", "2603:1000::/24"],
    "GitHub": ["140.82.112.0/20", "185.199.108.0/22", "192.30.252.0/22"],
    "X (Twitter)": ["104.244.40.0/21", "69.195.160.0/19"],
}
_OWNER_NETS = [(ipaddress.ip_network(net), name) for name, nets in _OWNERS.items() for net in nets]
_DOMAIN_OWNERS = [
    # only the Facebook site/app itself; graph/gateway/edge-* .facebook.com serve every Meta app
    (("www.facebook.com", "m.facebook.com", "web.facebook.com", "mbasic.facebook.com",
      "touch.facebook.com", "fb.com"), "Facebook"),
    (("messenger.com",), "Messenger"),
    (("instagram.com", "cdninstagram.com"), "Instagram"),
    (("whatsapp.net", "whatsapp.com"), "WhatsApp"),
    (("threads.net", "threads.com"), "Threads"),
    (("facebook.com", "fbcdn.net", "facebook.net", "fbsbx.com"), "Meta (shared servers)"),
    (("telegram.org", "t.me", "telegram.me", "tdesktop.com", "telesco.pe"), "Telegram"),
    (("youtube.com", "googlevideo.com", "ytimg.com", "youtu.be", "ggpht.com"), "YouTube"),
    (("google.com", "gstatic.com", "googleapis.com", "googleusercontent.com", "gvt1.com", "gvt2.com"), "Google"),
    (("tiktok.com", "tiktokcdn.com", "tiktokv.com", "byteoversea.com", "ibytedtos.com"), "TikTok"),
    (("twitter.com", "x.com", "twimg.com"), "X (Twitter)"),
    (("apple.com", "icloud.com", "mzstatic.com", "apple-dns.net"), "Apple"),
    (("netflix.com", "nflxvideo.net", "nflximg.net"), "Netflix"),
    (("spotify.com", "scdn.co", "spotifycdn.com"), "Spotify"),
    (("snapchat.com", "sc-cdn.net", "snapkit.com"), "Snapchat"),
    (("discord.com", "discord.gg", "discordapp.com", "discordapp.net"), "Discord"),
    (("openai.com", "chatgpt.com", "oaiusercontent.com"), "ChatGPT"),
    (("github.com", "githubusercontent.com"), "GitHub"),
    (("one.one.one.one", "cloudflare-dns.com"), "Cloudflare DNS (1.1.1.1)"),
    (("dns.google",), "Google DNS (8.8.8.8)"),
]


# reverse DNS names of addresses tell Meta's services apart (instagram-p3-shv-01-fra3.fbcdn.net ...)
_NAME_OWNERS = [
    (("instagram", "edge-ig-", "-ig-"), "Instagram"),
    (("whatsapp", "-wa-", "wa-wasp"), "WhatsApp"),  # call relays: edgeray-wa-wasp-shv-01-fra3.facebook.com
    (("messenger",), "Messenger"),
    # edge-star, edge-dgw, edge-mqtt, graph ... are used by every Meta app, not only Facebook
    (("facebook.com", "fbcdn.net", "facebook.net"), "Meta (shared servers)"),
    (("1e100.net",), "Google / YouTube"),
    (("telegram",), "Telegram"),
    (("amazonaws.com",), "Site on Amazon AWS"),
    (("googleusercontent.com",), "Site on Google Cloud"),
]


def name_owner(name: str) -> str:
    low = (name or "").lower()
    for needles, owner in _NAME_OWNERS:
        if any(n in low for n in needles):
            return owner
    return ""


def host_owner(host: str, name: str = "") -> str:
    """The service a site or address belongs to: from the address's reverse DNS name when it tells,
    else from the ranges and domains above ('' if unknown)."""
    by_name = name_owner(name)
    if by_name:
        return by_name
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        for suffixes, owner in _DOMAIN_OWNERS:
            if any(host == s or host.endswith("." + s) for s in suffixes):
                # instagram.ftia13-1.fna.fbcdn.net: the name itself can say the app
                return (name_owner(host) or owner) if owner == META else owner
        return ""
    for net, name in _OWNER_NETS:
        if ip.version == net.version and ip in net:
            return name
    return ""


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _reverse(ip: str) -> str:
    import socket
    try:
        return socket.gethostbyaddr(ip)[0].lower()
    except Exception:
        return ""


def resolve_names(path: str = None, limit: int = 120):
    """Look up the reverse DNS name of addresses seen in the last hours (once per address and
    retention period), in the background, so the API stays fast."""
    from concurrent.futures import ThreadPoolExecutor, wait
    conn = connect(path)
    try:
        since = _hour(_now() - timedelta(hours=6))
        todo = [h for (h,) in conn.execute(
            "SELECT DISTINCT host FROM sites WHERE hour >= ? AND host NOT IN (SELECT ip FROM names) "
            "ORDER BY host IN (SELECT host FROM calls) DESC LIMIT ?",
            (since, limit * 4)) if _is_ip(h)][:limit]
        if not todo:
            return
        pool = ThreadPoolExecutor(max_workers=8)
        futures = {pool.submit(_reverse, ip): ip for ip in todo}
        done, _ = wait(futures, timeout=40)
        pool.shutdown(wait=False, cancel_futures=True)
        stamp = _now().isoformat(timespec="seconds")
        rows = [(futures[f], f.result(), stamp) for f in done]
        with conn:
            conn.executemany("INSERT OR REPLACE INTO names VALUES (?,?,?)", rows)
    finally:
        conn.close()


# --- calls -------------------------------------------------------------------------------------
# Voice and video calls go over UDP to the app's call servers (relays / STUN), while chat, feeds and
# video streams use TCP or QUIC (UDP 443). So UDP to a messenger's servers on another port means a
# call was made. Only whether and when: Xray logs no per-connection bytes or duration, so voice and
# video look the same, and direct peer-to-peer calls go to the other person's IP, not a known server.

_STUN_PORTS = {3478, 3479, 5349} | set(range(19302, 19310))
_NOT_CALL_PORTS = {443, 80, 53, 853, 123, 5353}
META = "Meta (shared servers)"


CALLS_OUTBOUND = "ACTIVITY_CALLS"
_CALL_PORTS = "1-52,54-79,81-122,124-442,444-5352,5354-65535"


def calls_routing(outbounds: list):
    """An outbound + routing rules that send call traffic (UDP to Meta and Telegram, STUN ports) out
    through its own copy of the first outbound, so Xray counts its bytes apart (outbound stats).
    Only when the first outbound is a plain 'freedom' one: anything else is left alone."""
    if not outbounds or outbounds[0].get("protocol") != "freedom":
        return None, []
    outbound = deepcopy(outbounds[0])
    outbound["tag"] = CALLS_OUTBOUND
    ranges = _OWNERS["Meta (shared servers)"] + _OWNERS["Telegram"]
    rules = [
        {"type": "field", "network": "udp", "ip": ranges, "port": _CALL_PORTS, "outboundTag": CALLS_OUTBOUND},
        {"type": "field", "network": "udp", "port": "3478,3479,5349,19302-19309", "outboundTag": CALLS_OUTBOUND},
    ]
    return outbound, rules


def is_call_candidate(host: str, port: int) -> bool:
    if port in _NOT_CALL_PORTS:
        return False
    owner = host_owner(host)
    if owner in (META, "Telegram"):
        return True
    return port in _STUN_PORTS


def call_service(host: str, port: int, name: str = "") -> str:
    owner = host_owner(host, name)
    if owner == "WhatsApp":
        return "WhatsApp"
    if owner == "Instagram":
        return "Instagram"
    if owner == "Messenger":
        return "Messenger"
    if owner in (META, "Facebook") or owner.startswith("Meta"):
        return "WhatsApp / Instagram / Messenger"
    if owner == "Telegram":
        return "Telegram"
    if owner.startswith("Google"):
        return "Google Meet"
    return "Other app"


# Meta's call servers, by reverse DNS name. A call app first pings "edgeray" servers of several
# apps (an Instagram call also pings edgeray-msgr and edgeray-wa) to pick the fastest, then sends
# the media through a relay: edge-turnservice-<app> for Instagram/Messenger, wa-wasp for WhatsApp.
# So relays decide which app it was; pings only count when there is no relay.
_META_CALL_NAMES = [
    ("turnservice-instagram", "Instagram", 20),
    ("turnservice-msgr", "Messenger", 20),
    ("turnservice-messenger", "Messenger", 20),
    ("turnservice-facebook", "Messenger", 20),
    ("wa-wasp", "WhatsApp", 3),
    ("whatsapp", "WhatsApp", 3),
    ("-wa-", "WhatsApp", 3),
    ("edgeray-instagram", "Instagram", 1),
    ("edgeray-msgr", "Messenger", 0.5),
]


def _meta_call_app(name: str) -> Tuple[str, float]:
    low = (name or "").lower()
    for needle, app, weight in _META_CALL_NAMES:
        if needle in low:
            return app, weight
    return "", 0


CALL_SAMPLE_GAP = 95      # seconds without call traffic that end a call (node stats come every 30 s)
CALL_MIN_BYTES = 2000     # bytes per sample that count as a call still going
VIDEO_RATE = 15_000       # bytes/s (up + down) on average above which a call was video (voice: ~0.5-10 KB/s)
VIDEO_PEAK = 20_000       # or bytes/s in any 30-second sample
SPLIT_MIN = 60            # seconds between two call setups for them to be two calls


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace(" ", "T"))


def _refine_call(call: dict, samples: Dict[int, list]):
    """Use the calls outbound's traffic (every 30 s per node) for when the call really ended,
    how much it moved, and whether it was probably video."""
    start = call["_start"]
    last = start
    up = down = 0
    seen = False
    for node_id in call["nodes"]:
        for ts, s_up, s_down in samples.get(node_id, []):
            if ts < start:
                continue
            if ts - last > timedelta(seconds=CALL_SAMPLE_GAP):
                break
            if s_up + s_down >= CALL_MIN_BYTES:
                last = max(last, ts)
                up += s_up
                down += s_down
                seen = True
    if not seen:
        return
    call["_end"] = max(last, call["_last_seen"])
    _set_kind(call, samples)


def _set_kind(call: dict, samples: Dict[int, list]):
    """Traffic of the calls outbound while this call went on -> bytes, voice or video."""
    start, end = call["_start"], call["_end"]
    up = down = 0
    peak = 0.0
    for node_id in call["nodes"]:
        for ts, s_up, s_down in samples.get(node_id, []):
            # a sample holds the 30 s before it: count it if most of that is inside the call
            if start < ts <= end + timedelta(seconds=15):
                up += s_up
                down += s_down
                peak = max(peak, (s_up + s_down) / 30)
    call["up"], call["down"] = up, down
    seconds = max((end - start).total_seconds(), 1)
    if (up or down) and seconds >= 20:
        video = (up + down) / seconds > VIDEO_RATE or peak > VIDEO_PEAK
        call["kind"] = "video" if video else "voice"


def _split_call(call: dict, starts: list, samples: Dict[int, list]) -> list:
    """One call per call setup: back-to-back calls (no quiet time between) are told apart by the
    burst of new flows each new call opens."""
    points = [call["_start"]]
    for ts in sorted(starts):
        if call["_start"] < ts < call["_end"] and (ts - points[-1]).total_seconds() >= SPLIT_MIN:
            points.append(ts)
    if len(points) == 1:
        return [call]
    parts = []
    for i, begin in enumerate(points):
        part = dict(call, nodes=list(call["nodes"]))
        part["_start"] = begin
        part["_end"] = points[i + 1] if i + 1 < len(points) else call["_end"]
        part["conns"] = 0  # not split per part
        part["kind"], part["up"], part["down"] = "", 0, 0
        if samples:
            _set_kind(part, samples)
        parts.append(part)
    return parts


def _merge_calls(rows, samples: Optional[Dict[int, list]] = None, starts: Optional[list] = None) -> list:
    """rows: (slot, node_id, host, port, conns, name[, first_seen, last_seen]) -> calls per app,
    nearby slots joined. samples: {node_id: [(datetime, up, down)]} of the calls outbound.
    All Meta servers seen in one slot belong to one call; the app is the one with the strongest
    signal (relay before pings)."""
    by_service: Dict[str, list] = defaultdict(list)
    meta: Dict[str, list] = defaultdict(list)
    for row in rows:
        slot, node_id, host, port, conns, name = row[:6]
        first, last = (row[6], row[7]) if len(row) > 7 else (None, None)
        service = call_service(host, port, name or "")
        if service in ("WhatsApp", "Instagram", "Messenger", "WhatsApp / Instagram / Messenger"):
            meta[slot].append((node_id, conns, name or "", first, last))
        else:
            by_service[service].append((slot, node_id, conns, first, last))
    for slot, items in meta.items():
        score: Dict[str, float] = defaultdict(float)
        for _, conns, name, _, _ in items:
            app, weight = _meta_call_app(name)
            if app:
                score[app] += weight * conns
        service = max(score, key=score.get) if score else "WhatsApp / Instagram / Messenger"
        for node_id, conns, _, first, last in items:
            by_service[service].append((slot, node_id, conns, first, last))
    calls = []
    gap = timedelta(minutes=CALL_SLOT * 2)
    for service, items in by_service.items():
        items.sort()
        current = None
        items.sort(key=lambda x: x[0])
        for slot, node_id, conns, first, last in items:
            start = datetime.strptime(slot, "%Y-%m-%d %H:%M")
            first_dt = _parse(first) if first else start
            last_dt = _parse(last) if last else first_dt
            if current and start - current["_last"] <= gap:
                current["_last"] = start
                current["conns"] += conns
                current["nodes"].add(node_id)
                current["_start"] = min(current["_start"], first_dt)
                current["_last_seen"] = max(current["_last_seen"], last_dt)
                current["exact"] = current["exact"] and bool(first)
                continue
            current = {"service": service, "_first": start, "_last": start, "conns": conns, "nodes": {node_id},
                       "_start": first_dt, "_last_seen": last_dt, "exact": bool(first)}
            calls.append(current)
    done = []
    for c in calls:
        c["nodes"] = sorted(c["nodes"])
        # without traffic samples: until the end of the last 5-minute slot the call was seen in
        c["_end"] = c["_last"] + timedelta(minutes=CALL_SLOT)
        c["kind"], c["up"], c["down"] = "", 0, 0
        if c["exact"] and samples:
            c["_end"] = c["_last_seen"]
            _refine_call(c, samples)
            if c["_end"] == c["_last_seen"] and not c["up"]:
                # no traffic seen for it: a short ring or ping; keep at least a minute
                c["_end"] = max(c["_last_seen"], c["_start"] + timedelta(minutes=1))
        if c["exact"] and starts:
            done.extend(_split_call(c, starts, samples or {}))
        else:
            done.append(c)
    calls = done
    for c in calls:
        c["start"] = c.pop("_start").isoformat(timespec="seconds")
        c["end"] = c.pop("_end").isoformat(timespec="seconds")
        for key in ("_first", "_last", "_last_seen"):
            c.pop(key)
    return sorted(calls, key=lambda c: c["start"], reverse=True)


def _short_domain(host: str) -> str:
    parts = host.split(".")
    if _is_ip(host) or len(parts) <= 2:
        return host
    two = ".".join(parts[-2:])
    # example.co.uk, example.com.tr ...
    if len(parts[-2]) <= 3 and len(parts[-1]) == 2 and len(parts) >= 3:
        return ".".join(parts[-3:])
    return two


def service_label(host: str, name: str = "") -> str:
    """The service shown for an address: known service, else the site's domain, else "Other"
    (the reverse name of an unknown IP is mostly the hosting company, not the site)."""
    return host_owner(host, name) or ("" if _is_ip(host) else _short_domain(host)) or "Other"


def usage_by_service(traffic_rows, site_rows) -> list:
    """Estimated upload/download per service: each hour's real traffic on a node is shared out by
    the number of connections to each service in that hour on that node. Xray counts bytes per
    user only, so this is an estimate (one video connection can carry more than a hundred chats)."""
    conns: Dict[Tuple[str, int], Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for hour, node_id, host, c, name in site_rows:
        conns[(hour, node_id)][service_label(host, name or "")] += c
    usage: Dict[str, list] = defaultdict(lambda: [0.0, 0.0, 0])
    for hour, node_id, up, down in traffic_rows:
        shares = conns.get((hour, node_id))
        if not shares:
            item = usage["Other"]
            item[0] += up
            item[1] += down
            continue
        total = sum(shares.values())
        for service, c in shares.items():
            item = usage[service]
            item[0] += up * c / total
            item[1] += down * c / total
    for (hour, node_id), shares in conns.items():
        for service, c in shares.items():
            usage[service][2] += c
    rows = [{"service": k, "up": int(v[0]), "down": int(v[1]), "conns": v[2]} for k, v in usage.items()]
    rows.sort(key=lambda r: r["up"] + r["down"], reverse=True)
    return rows[:60]


def using_now(user_id: int, names: Dict[str, str], now: Optional[datetime] = None) -> list:
    """What the user has been using in the last NOW_MINUTES minutes, by service, busiest first."""
    now = now or _now()
    since = now - timedelta(minutes=NOW_MINUTES)
    with _lock:
        hosts = [(h, v[0], v[1]) for h, v in _recent.get(user_id, {}).items() if v[0] >= since]
    services: Dict[str, list] = {}
    for host, last, conns in hosts:
        label = service_label(host, names.get(host, ""))
        item = services.setdefault(label, [last, 0])
        item[0] = max(item[0], last)
        item[1] += conns
    return [{"service": k, "last_seen": v[0].isoformat(timespec="seconds"), "conns": v[1]}
            for k, v in sorted(services.items(), key=lambda kv: (kv[0] == "Other", -kv[1][1]))][:12]


# --- user agent -> app and operating system --------------------------------------------------

_APPS = [
    (r"^v2rayNG", "v2rayNG", "Android"),
    (r"^v2rayN/", "v2rayN", "Desktop"),
    (r"^V2Box", "V2Box", None),
    (r"^Happ", "Happ", None),
    (r"^[Ss]treisand", "Streisand", "iOS"),
    (r"^Shadowrocket", "Shadowrocket", "iOS"),
    (r"^[Hh]iddify", "Hiddify", None),
    (r"^SFA", "sing-box", "Android"),
    (r"^SFI", "sing-box", "iOS"),
    (r"^SFM", "sing-box", "macOS"),
    (r"^SFT", "sing-box", "tvOS"),
    (r"^sing-box", "sing-box", None),
    (r"^[Kk]aring", "Karing", None),
    (r"^NekoBox", "NekoBox", "Android"),
    (r"^[Nn]eko[Rr]ay", "NekoRay", "Desktop"),
    (r"^FlClash", "FlClash", None),
    (r"^[Cc]lash[-_ ]?[Mm]eta[-_ ]?for[-_ ]?[Aa]ndroid|^ClashForAndroid", "Clash", "Android"),
    (r"^[Cc]lash[-_ ]?[Vv]erge|^[Cc]lash[-_ ]?for[-_ ]?[Ww]indows|^[Cc]lash[Xx]", "Clash", "Desktop"),
    (r"^[Cc]lash|^[Mm]ihomo|^[Ss]tash", "Clash", None),
    (r"^v2ray[Tt]un", "v2rayTun", None),
    (r"^[Nn]apsternet|^NPV", "NapsternetV", None),
    (r"^[Oo]utline", "Outline", None),
    (r"^(facebookexternalhit|TelegramBot|WhatsApp|Twitterbot|Slackbot)", "Link preview", "Bot"),
    (r"^Mozilla/", "Browser", None),
]
_OS = [
    (r"android", "Android"),
    (r"iphone|ipad|ios", "iOS"),
    (r"windows|win64|win32", "Windows"),
    (r"mac ?os|macintosh|darwin", "macOS"),
    (r"linux", "Linux"),
]


def parse_client(user_agent: str) -> Tuple[str, str]:
    ua = (user_agent or "").strip()
    if not ua:
        return "", ""
    app, os_name = ua.split("/")[0].split(" ")[0][:40], None
    for pattern, name, fixed_os in _APPS:
        if re.match(pattern, ua):
            app, os_name = name, fixed_os
            break
    if not os_name:
        low = ua.lower()
        for pattern, name in _OS:
            if re.search(pattern, low):
                os_name = name
                break
    return app, os_name or ""


# --- reading the cores' logs ------------------------------------------------------------------

_readers: Dict[int, Tuple[object, threading.Thread]] = {}


def _source_alive(node_id: int, source) -> bool:
    from app import xray
    if node_id == MAIN_CORE:
        return xray.core is source and xray.core.started
    node = xray.nodes.get(node_id)
    return node is source and node.connected


def _read(node_id: int, source):
    try:
        with source.get_logs() as buf:
            while _source_alive(node_id, source):
                chunk = []
                while buf:
                    chunk.append(buf.popleft())
                if chunk:
                    add_access_lines(node_id, "\n".join(chunk))
                time.sleep(0.5)
    except Exception as exc:  # node gone or log stream broken; ensure_readers starts a new one
        logger.debug(f"activity log reader for node {node_id} stopped: {exc}")


def ensure_readers():
    """Keep one log reader per running core (main core + connected nodes)."""
    from app import xray
    sources = {}
    if xray.core.started:
        sources[MAIN_CORE] = xray.core
    for node_id, node in list(xray.nodes.items()):
        if node.connected:
            sources[node_id] = node
    for node_id, source in sources.items():
        current = _readers.get(node_id)
        if current and current[0] is source and current[1].is_alive():
            continue
        thread = threading.Thread(target=_read, args=(node_id, source), daemon=True,
                                  name=f"activity-log-{node_id}")
        _readers[node_id] = (source, thread)
        thread.start()


# --- queries for the API ----------------------------------------------------------------------

def user_activity(user_id: int, since: datetime, until: datetime, created_at: Optional[datetime] = None,
                  path: str = None, now: Optional[datetime] = None, last_user_agent: str = "",
                  last_sub_update: Optional[datetime] = None) -> dict:
    flush(path)
    oldest = (now or _now()) - timedelta(days=USER_ACTIVITY_DAYS)
    if since < oldest:
        since = oldest
    if created_at and since < created_at:
        since = created_at
    h_since, h_until = _hour(since), _hour(until)
    s_since, s_until = since.isoformat(timespec="seconds"), until.isoformat(timespec="seconds")
    conn = connect(path)
    try:
        traffic = [
            {"hour": h, "node_id": n, "up": u, "down": d}
            for h, n, u, d in conn.execute(
                "SELECT hour, node_id, up, down FROM traffic WHERE user_id = ? AND hour BETWEEN ? AND ? "
                "ORDER BY hour", (user_id, h_since, h_until))]
        sites = [
            {"host": h, "name": n or "", "owner": host_owner(h, n), "conns": c, "first_hour": f, "last_hour": la,
             "nodes": sorted({int(x) for x in ns.split(",")})}
            for h, c, f, la, ns, n in conn.execute(
                "SELECT s.host, SUM(s.conns), MIN(s.hour), MAX(s.hour), GROUP_CONCAT(DISTINCT s.node_id), "
                "(SELECT name FROM names WHERE ip = s.host) FROM sites s "
                "WHERE s.user_id = ? AND s.hour BETWEEN ? AND ? GROUP BY s.host ORDER BY SUM(s.conns) DESC LIMIT 500",
                (user_id, h_since, h_until))]
        ips = [
            {"ip": i, "node_id": n, "first_seen": f, "last_seen": la, "conns": c}
            for i, n, f, la, c in conn.execute(
                "SELECT ip, node_id, first_seen, last_seen, conns FROM ips WHERE user_id = ? "
                "AND last_seen >= ? AND first_seen <= ? ORDER BY last_seen DESC LIMIT 300",
                (user_id, s_since, s_until))]
        clients = []
        for a, i, f, la, c in conn.execute(
                "SELECT user_agent, ip, first_seen, last_seen, count FROM clients WHERE user_id = ? "
                "AND last_seen >= ? AND first_seen <= ? ORDER BY last_seen DESC LIMIT 200",
                (user_id, s_since, s_until)):
            app, os_name = parse_client(a)
            clients.append({"user_agent": a, "app": app, "os": os_name, "ip": i,
                            "first_seen": f, "last_seen": la, "count": c})
        # the panel itself keeps the last subscription update (from before the log was on, too)
        if last_user_agent and last_sub_update and not any(x["user_agent"] == last_user_agent for x in clients):
            app, os_name = parse_client(last_user_agent)
            stamp = last_sub_update.isoformat(timespec="seconds")
            clients.append({"user_agent": last_user_agent, "app": app, "os": os_name, "ip": "",
                            "first_seen": stamp, "last_seen": stamp, "count": 1})
        with _lock:
            recent_hosts = list(_recent.get(user_id, {}))
        names = {}
        for i in range(0, len(recent_hosts), 400):
            chunk = recent_hosts[i:i + 400]
            names.update(conn.execute(
                f"SELECT ip, name FROM names WHERE ip IN ({','.join('?' * len(chunk))})", chunk).fetchall())
        now_list = using_now(user_id, names, now)
        usage = usage_by_service(
            [(r["hour"], r["node_id"], r["up"], r["down"]) for r in traffic],
            conn.execute(
                "SELECT s.hour, s.node_id, s.host, s.conns, (SELECT name FROM names WHERE ip = s.host) FROM sites s "
                "WHERE s.user_id = ? AND s.hour BETWEEN ? AND ?", (user_id, h_since, h_until)).fetchall())
        call_rows = conn.execute(
            "SELECT c.slot, c.node_id, c.host, c.port, c.conns, (SELECT name FROM names WHERE ip = c.host), "
            "c.first_seen, c.last_seen FROM calls c WHERE c.user_id = ? AND c.slot BETWEEN ? AND ? LIMIT 5000",
            (user_id, _slot(since), _slot(until))).fetchall()
        samples: Dict[int, list] = defaultdict(list)
        if call_rows:
            first_slot = min(r[0] for r in call_rows)
            for ts, node_id, up, down in conn.execute(
                    "SELECT ts, node_id, up, down FROM call_traffic WHERE ts >= ? ORDER BY ts",
                    (_parse(first_slot).isoformat(timespec="seconds"),)):
                samples[node_id].append((_parse(ts), up, down))
        starts = [_parse(ts) for (ts,) in conn.execute(
            "SELECT ts FROM call_starts WHERE user_id = ? AND ts >= ?", (user_id, s_since))]
        calls = _merge_calls(call_rows, samples, starts)
    finally:
        conn.close()
    return {"enabled": ENABLED, "days": USER_ACTIVITY_DAYS, "since": s_since, "until": s_until,
            "traffic": traffic, "sites": sites, "ips": ips, "clients": clients, "calls": calls,
            "now": now_list, "usage": usage, "now_minutes": NOW_MINUTES, "server_time": (now or _now()).isoformat(timespec="seconds")}
