"""User activity log (USER_ACTIVITY_LOG). Run inside the Marzban image, like the other tests."""
from collections import defaultdict
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import activity
from app.jobs import record_usages

NOW = datetime(2026, 12, 17, 10, 20, 0)


@pytest.fixture
def db(tmp_path):
    activity._traffic.clear(), activity._sites.clear(), activity._ips.clear(), activity._clients.clear()
    activity._calls.clear(), activity._recent.clear(), activity._call_traffic.clear(), activity._bursts.clear(), activity._call_starts.clear()
    return str(tmp_path / "activity.sqlite3")


@pytest.mark.parametrize("line, expected", [
    ("2026/12/17 10:20:01.123456 from 5.6.7.8:40312 accepted tcp:www.Google.com:443 [VLESS_WS_443 >> DIRECT] email: 13.sheyda",
     {"uid": 13, "ip": "5.6.7.8", "host": "www.google.com", "port": "443", "proto": "tcp"}),
    ("2026/12/17 10:20:01 from tcp:5.6.7.8:0 accepted udp:1.1.1.1:53 [VLESS_WS_2086 -> direct] email: 7.bob_2",
     {"uid": 7, "ip": "5.6.7.8", "host": "1.1.1.1", "port": "53", "proto": "udp"}),
    ("2026/12/17 10:20:01 from [2a01:db8::5]:1234 accepted tcp:[2001:db8::1]:443 [in >> out] email: 2.x",
     {"uid": 2, "ip": "2a01:db8::5", "host": "2001:db8::1", "port": "443", "proto": "tcp"}),
    ("from 5.6.7.8:1 accepted tcp:example.com.:80 [VLESS_WS_443 >> DIRECT] email: 3.a.b",
     {"uid": 3, "ip": "5.6.7.8", "host": "example.com", "port": "80", "proto": "tcp"}),
])
def test_parse_access_line(line, expected):
    assert activity.parse_access_line(line) == expected


@pytest.mark.parametrize("line", [
    "2026/12/17 10:20:01 [Warning] core: Xray 25.3.6 started",
    "2026/12/17 10:20:01 from 127.0.0.1:5000 accepted tcp:127.0.0.1:62051 [API_INBOUND >> API]",
    "2026/12/17 10:20:01 from 5.6.7.8:1 rejected  proxy/vless/encoding: invalid request user id",
])
def test_other_lines_are_ignored(line):
    assert activity.parse_access_line(line) is None


def test_sites_ips_traffic_and_clients_are_stored(db):
    lines = "\n".join([
        "2026/12/17 10:20:01 from 5.6.7.8:1 accepted tcp:www.google.com:443 [A >> DIRECT] email: 13.sheyda",
        "2026/12/17 10:20:02 from 5.6.7.8:2 accepted tcp:www.google.com:443 [A >> DIRECT] email: 13.sheyda",
        "2026/12/17 10:20:03 from 9.9.9.9:3 accepted tcp:telegram.org:443 [A >> DIRECT] email: 13.sheyda",
        "2026/12/17 10:20:03 from 1.1.1.1:3 accepted tcp:other.com:443 [A >> DIRECT] email: 14.other",
    ])
    activity.add_access_lines(2, lines, now=NOW)
    activity.add_access_lines(0, lines.splitlines()[0], now=NOW)
    activity.add_traffic({None: {"13": [100, 900]}, 2: {"13": [10, 90], "14": [0, 0]}}, now=NOW)
    activity._clients[(13, "Happ/4.1.3/Windows/2608", "5.6.7.8")] = ["2026-12-17T10:10:00", "2026-12-17T10:15:00", 2]
    activity.flush(db, now=NOW)
    # a second flush adds to the same hour instead of replacing it
    activity.add_traffic({2: {"13": [5, 5]}}, now=NOW)
    activity.flush(db, now=NOW)

    data = activity.user_activity(13, NOW - timedelta(hours=24), NOW, path=db, now=NOW)
    assert sorted((t["node_id"], t["up"], t["down"]) for t in data["traffic"]) == [(0, 100, 900), (2, 15, 95)]
    assert [(s["host"], s["conns"], s["nodes"]) for s in data["sites"]] == [
        ("www.google.com", 3, [0, 2]), ("telegram.org", 1, [2])]
    assert sorted((i["ip"], i["node_id"], i["conns"]) for i in data["ips"]) == [
        ("5.6.7.8", 0, 1), ("5.6.7.8", 2, 2), ("9.9.9.9", 2, 1)]
    client = data["clients"][0]
    assert (client["app"], client["os"], client["count"], client["ip"]) == ("Happ", "Windows", 2, "5.6.7.8")
    other = activity.user_activity(14, NOW - timedelta(hours=24), NOW, path=db, now=NOW)
    assert [s["host"] for s in other["sites"]] == ["other.com"] and other["traffic"] == []


def test_range_creation_date_and_retention(db):
    old = NOW - timedelta(days=activity.USER_ACTIVITY_DAYS, hours=2)
    activity.add_access_lines(1, "from 5.6.7.8:1 accepted tcp:old.com:443 [A >> B] email: 13.s", now=old)
    activity.add_access_lines(1, "from 5.6.7.8:1 accepted tcp:yesterday.com:443 [A >> B] email: 13.s",
                              now=NOW - timedelta(hours=30))
    activity.add_access_lines(1, "from 5.6.7.8:1 accepted tcp:today.com:443 [A >> B] email: 13.s", now=NOW)
    activity.flush(db, now=NOW)
    conn = activity.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 3  # a plain flush keeps old rows
    activity.flush(db, now=NOW, purge=True)  # the hourly purge drops old.com, past the retention
    assert conn.execute("SELECT COUNT(*) FROM sites").fetchone()[0] == 2
    conn.close()
    week = activity.user_activity(13, NOW - timedelta(days=30), NOW, path=db, now=NOW)
    assert {s["host"] for s in week["sites"]} == {"yesterday.com", "today.com"}
    day = activity.user_activity(13, NOW - timedelta(hours=24), NOW, path=db, now=NOW)
    assert {s["host"] for s in day["sites"]} == {"today.com"}
    # a user created an hour ago does not see what an older user with the same id did
    fresh = activity.user_activity(13, NOW - timedelta(days=30), NOW, created_at=NOW - timedelta(hours=1), path=db, now=NOW)
    assert {s["host"] for s in fresh["sites"]} == {"today.com"}


def test_delete_user(db):
    activity.add_access_lines(1, "from 5.6.7.8:1 accepted tcp:a.com:443 [A >> B] email: 13.s", now=NOW)
    activity.flush(db, now=NOW)
    activity.add_access_lines(1, "from 5.6.7.8:1 accepted tcp:b.com:443 [A >> B] email: 13.s", now=NOW)
    activity.delete_user(13, path=db)
    data = activity.user_activity(13, NOW - timedelta(hours=24), NOW, path=db, now=NOW)
    assert data["sites"] == [] and data["ips"] == []


def test_sub_fetch_needs_the_setting(db, monkeypatch):
    activity.add_sub_fetch(13, "v2rayNG/1.10.8", "5.6.7.8")
    assert not activity._clients
    monkeypatch.setattr(activity, "ENABLED", True)
    activity.add_sub_fetch(13, "v2rayNG/1.10.8", "5.6.7.8")
    activity.add_sub_fetch(13, "v2rayNG/1.10.8", "5.6.7.8")
    assert [v[2] for v in activity._clients.values()] == [2]


def test_client_ip_prefers_cdn_headers():
    req = lambda headers, host="10.0.0.1": SimpleNamespace(headers=headers, client=SimpleNamespace(host=host))
    assert activity.client_ip(req({"cf-connecting-ip": "5.6.7.8", "x-forwarded-for": "1.1.1.1"})) == "5.6.7.8"
    assert activity.client_ip(req({"x-forwarded-for": "5.6.7.8, 172.70.1.1"})) == "5.6.7.8"
    assert activity.client_ip(req({})) == "10.0.0.1"


@pytest.mark.parametrize("ua, expected", [
    ("Happ/4.1.3/Windows/2608301920503", ("Happ", "Windows")),
    ("Happ/3.1.0/Android/123", ("Happ", "Android")),
    ("V2Box 10.2.1/iOS 26.0", ("V2Box", "iOS")),
    ("v2rayNG/1.10.8", ("v2rayNG", "Android")),
    ("v2rayN/7.25.15", ("v2rayN", "Desktop")),
    ("Streisand", ("Streisand", "iOS")),
    ("HiddifyNext/2.5.7 (android) like ClashMeta v2ray sing-box", ("Hiddify", "Android")),
    ("SFI/1.12.0 (iOS 18)", ("sing-box", "iOS")),
    ("clash-verge/v2.0.1", ("Clash", "Desktop")),
    ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131", ("Browser", "Linux")),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X)", ("Browser", "iOS")),
    ("facebookexternalhit/1.1", ("Link preview", "Bot")),
    ("SomeNewApp/1.0", ("SomeNewApp", "")),
    ("", ("", "")),
])
def test_parse_client(ua, expected):
    assert activity.parse_client(ua) == expected


def test_users_stats_keep_upload_and_download_apart():
    stats = [SimpleNamespace(name="13.sheyda", link="uplink", value=10),
             SimpleNamespace(name="13.sheyda", link="downlink", value=90),
             SimpleNamespace(name="14.other", link="downlink", value=5),
             SimpleNamespace(name="15.idle", link="downlink", value=0)]
    api = SimpleNamespace(get_users_stats=lambda reset, timeout: stats)
    links = defaultdict(lambda: [0, 0])
    params = record_usages.get_users_stats(api, links)
    assert sorted((p["uid"], p["value"]) for p in params) == [("13", 100), ("14", 5)]
    assert dict(links) == {"13": [10, 90], "14": [0, 5]}
    assert record_usages.get_users_stats(api) == params  # the old call still works


@pytest.mark.parametrize("host, owner", [
    ("157.240.0.1", "Meta (shared servers)"),
    ("57.144.244.192", "Meta (shared servers)"),
    ("2a03:2880:f37a:c0:face:b00c:0:43fe", "Meta (shared servers)"),
    ("i.instagram.com", "Instagram"),
    ("scontent-fra3-1.cdninstagram.com", "Instagram"),
    ("instagram.ftia13-1.fna.fbcdn.net", "Instagram"),
    ("graph.facebook.com", "Meta (shared servers)"),
    ("z-m-gateway.facebook.com", "Meta (shared servers)"),
    ("connect.facebook.net", "Meta (shared servers)"),
    ("www.facebook.com", "Facebook"),
    ("web.facebook.com", "Facebook"),
    ("g.whatsapp.net", "WhatsApp"),
    ("149.154.167.51", "Telegram"),
    ("rr3---sn-4g5e6nsz.googlevideo.com", "YouTube"),
    ("www.gstatic.com", "Google"),
    ("1.1.1.1", "Cloudflare DNS (1.1.1.1)"),
    ("104.21.49.121", "Site behind Cloudflare"),
    ("notinstagram.com", ""),
    ("5.6.7.8", ""),
])
def test_host_owner(host, owner):
    assert activity.host_owner(host) == owner


def test_last_sub_update_from_the_panel_is_listed(db):
    data = activity.user_activity(13, NOW - timedelta(hours=24), NOW, path=db, now=NOW,
                                  last_user_agent="V2Box 10.2.1/iOS 26.0", last_sub_update=NOW - timedelta(hours=2))
    assert [(c["app"], c["os"], c["ip"]) for c in data["clients"]] == [("V2Box", "iOS", "")]
    activity._clients[(13, "V2Box 10.2.1/iOS 26.0", "5.6.7.8")] = ["2026-12-17T10:00:00", "2026-12-17T10:00:00", 1]
    data = activity.user_activity(13, NOW - timedelta(hours=24), NOW, path=db, now=NOW,
                                  last_user_agent="V2Box 10.2.1/iOS 26.0", last_sub_update=NOW - timedelta(hours=2))
    assert [(c["app"], c["ip"]) for c in data["clients"]] == [("V2Box", "5.6.7.8")]


@pytest.mark.parametrize("name, owner", [
    ("instagram-p3-shv-01-fra3.fbcdn.net", "Instagram"),
    ("edge-ig-dgw-shv-01-lhr6.facebook.com", "Instagram"),
    ("whatsapp-chatd-edge-shv-01-lhr6.facebook.com", "WhatsApp"),
    ("whatsapp-cdn-shv-01-fra3.fbcdn.net", "WhatsApp"),
    ("edge-star-shv-01-fra3.facebook.com", "Meta (shared servers)"),
    ("edgeray-wa-wasp-shv-01-fra3.facebook.com", "WhatsApp"),
    ("edgeray-wa-wasp6-shv-01-fra3.facebook.com", "WhatsApp"),
    ("edge-star-shv-01-waw1.facebook.com", "Meta (shared servers)"),
    ("edge-mqtt-shv-01-lhr6.facebook.com", "Meta (shared servers)"),
    ("edge-dgw-shv-01-lhr6.facebook.com", "Meta (shared servers)"),
    ("whatsapp-chatd-igd-p3-edge2-shv-01-lhr6.facebook.com", "WhatsApp"),
    ("xx-fbcdn-shv-01-fra3.fbcdn.net", "Meta (shared servers)"),
    ("fra16s48-in-f14.1e100.net", "Google / YouTube"),
])
def test_reverse_names_tell_services_apart(name, owner):
    assert activity.host_owner("157.240.0.1" if "fb" in name or "facebook" in name else "142.250.1.1", name) == owner


def test_names_are_resolved_and_listed(db, monkeypatch):
    monkeypatch.setattr(activity, "_now", lambda: NOW)
    monkeypatch.setattr(activity, "_reverse", lambda ip: {"157.240.0.1": "instagram-p3-shv-01-fra3.fbcdn.net"}.get(ip, ""))
    activity.add_access_lines(1, "from 5.6.7.8:1 accepted tcp:157.240.0.1:443 [A >> B] email: 13.s\n"
                                 "from 5.6.7.8:1 accepted tcp:157.240.0.2:443 [A >> B] email: 13.s\n"
                                 "from 5.6.7.8:1 accepted tcp:example.com:443 [A >> B] email: 13.s", now=NOW)
    activity.flush(db, now=NOW)
    activity.resolve_names(db)
    data = activity.user_activity(13, NOW - timedelta(hours=24), NOW, path=db, now=NOW)
    got = {s["host"]: (s["name"], s["owner"]) for s in data["sites"]}
    assert got["157.240.0.1"] == ("instagram-p3-shv-01-fra3.fbcdn.net", "Instagram")
    assert got["157.240.0.2"] == ("", "Meta (shared servers)")
    assert got["example.com"] == ("", "")


def _udp(dst, uid=13):
    return f"2026/12/17 12:10:00 from 5.6.7.8:1000 accepted udp:{dst} [VLESS_WS_443 >> DIRECT] email: {uid}.bob"


def test_calls_are_found_and_joined(db, monkeypatch):
    monkeypatch.setattr(activity, "_now", lambda: NOW)
    monkeypatch.setattr(activity, "_reverse", lambda ip: {"157.240.0.9": "whatsapp-chatd-edge-shv-01-lhr6.facebook.com"}.get(ip, ""))
    t0 = NOW - timedelta(hours=2)
    # WhatsApp call: 12 minutes of UDP 3478 to a Meta relay
    for minute in (0, 4, 8, 12):
        activity.add_access_lines(1, _udp("157.240.0.9:3478"), now=t0 + timedelta(minutes=minute))
    # Telegram call an hour later
    activity.add_access_lines(2, _udp("91.108.56.130:599"), now=t0 + timedelta(hours=1))
    # not calls: QUIC to Instagram, DNS, TCP to Telegram, UDP to an unknown host on a random port
    activity.add_access_lines(1, _udp("157.240.0.1:443") + "\n" + _udp("1.1.1.1:53") + "\n" + _udp("203.0.113.5:40000")
                              + "\n" + _udp("149.154.167.51:443").replace("udp:", "tcp:"), now=t0)
    activity.flush(db, now=NOW)
    activity.resolve_names(db)
    calls = activity.user_activity(13, NOW - timedelta(hours=24), NOW, path=db, now=NOW)["calls"]
    assert [(c["service"], c["nodes"]) for c in calls] == [("Telegram", [2]), ("WhatsApp", [1])]
    whatsapp = calls[1]
    start = activity._slot(t0)
    assert whatsapp["start"].startswith(start.replace(" ", "T"))
    assert whatsapp["conns"] == 4
    assert datetime.fromisoformat(whatsapp["end"]) - datetime.fromisoformat(whatsapp["start"]) == timedelta(minutes=15)
    # a stun server of an unknown app counts as a call of some other app
    assert activity.call_service("203.0.113.5", 3478) == "Other app"
    assert activity.is_call_candidate("203.0.113.5", 3478) and not activity.is_call_candidate("203.0.113.5", 40000)


def test_calls_follow_retention_and_user_delete(db):
    activity.add_access_lines(1, _udp("91.108.56.130:599"), now=NOW - timedelta(days=6))
    activity.add_access_lines(1, _udp("91.108.56.130:599"), now=NOW - timedelta(hours=1))
    activity.flush(db, now=NOW, purge=True)
    conn = activity.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 1
    activity.delete_user(13, path=db)
    assert conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0


def test_using_now(db, monkeypatch):
    monkeypatch.setattr(activity, "_now", lambda: NOW)
    monkeypatch.setattr(activity, "_reverse", lambda ip: {"157.240.0.1": "instagram-p3-shv-01-fra3.fbcdn.net"}.get(ip, ""))
    line = "from 5.6.7.8:1 accepted tcp:{} [A >> B] email: 13.s"
    # an hour ago: not "now"
    activity.add_access_lines(1, line.format("www.tiktok.com:443"), now=NOW - timedelta(hours=1))
    activity.add_access_lines(1, "\n".join([line.format("157.240.0.1:443")] * 3 + [
        line.format("rr3---sn-4g5e6nsz.googlevideo.com:443"), line.format("news.example.co.uk:443"),
        line.format("203.0.113.5:443"), line.format("198.51.100.7:443")]), now=NOW - timedelta(minutes=2))
    monkeypatch.setattr(activity, "_reverse", lambda ip: {"157.240.0.1": "instagram-p3-shv-01-fra3.fbcdn.net",
                                                          "198.51.100.7": "li123-45.members.linode.com"}.get(ip, ""))
    activity.flush(db, now=NOW)
    activity.resolve_names(db)
    data = activity.user_activity(13, NOW - timedelta(hours=1), NOW, path=db, now=NOW)
    assert [(x["service"], x["conns"]) for x in data["now"]] == [
        ("Instagram", 3), ("YouTube", 1), ("example.co.uk", 1), ("Other", 2)]
    assert data["now_minutes"] == activity.NOW_MINUTES
    activity.flush(db, now=NOW + timedelta(minutes=30))  # forgotten after RECENT_KEEP minutes
    assert activity.using_now(13, {}, now=NOW + timedelta(minutes=30)) == []


def test_whatsapp_call_relay_names():
    assert activity.call_service("57.144.249.54", 3478, "edgeray-wa-wasp-shv-01-fra3.facebook.com") == "WhatsApp"
    # a Meta relay whose name does not say the app is not called Messenger
    assert activity.call_service("57.144.249.55", 3478, "edgeray-shv-01-fra3.facebook.com") == "WhatsApp / Instagram / Messenger"


def _meta_call_rows(slot, *names_and_conns):
    return [(slot, 1, f"2a03:2880::{i}", 3478, c, n) for i, (n, c) in enumerate(names_and_conns)]


def test_instagram_call_is_not_whatsapp():
    # what a real Instagram call looked like: relay + pings to Instagram, Messenger and WhatsApp
    rows = _meta_call_rows("2026-12-17 14:15",
        ("edge-turnservice-instagram6-shv-01-fra3.facebook.com", 12),
        ("edgeray-instagram6-shv-01-dus1.facebook.com", 4), ("edgeray-msgr6-shv-01-fra3.facebook.com", 4),
        ("edgeray-msgr-shv-01-dus1.facebook.com", 1), ("edgeray-wa-wasp-shv-01-fra9.facebook.com", 2),
        ("edgeray-wa-wasp6-shv-01-fra9.facebook.com", 3))
    # and a real WhatsApp call: only wa-wasp relays
    rows += _meta_call_rows("2026-12-17 14:00",
        ("edgeray-wa-wasp-shv-01-fra3.facebook.com", 3), ("edgeray-wa-wasp6-shv-01-fra3.facebook.com", 4))
    calls = activity._merge_calls(rows)
    assert [(c["service"], c["start"][11:16]) for c in calls] == [("Instagram", "14:15"), ("WhatsApp", "14:00")]


def test_usage_by_service_shares_each_hour():
    traffic = [("2026-12-17 10:00", 1, 100, 1000), ("2026-12-17 11:00", 1, 50, 500)]
    sites = [("2026-12-17 10:00", 1, "157.240.0.1", 3, "instagram-p3-shv-01-fra3.fbcdn.net"),
             ("2026-12-17 10:00", 1, "www.gstatic.com", 1, None),
             ("2026-12-17 11:00", 1, "news.example.co.uk", 5, None)]
    usage = {r["service"]: (r["up"], r["down"], r["conns"]) for r in activity.usage_by_service(traffic, sites)}
    assert usage == {"Instagram": (75, 750, 3), "Google": (25, 250, 1), "example.co.uk": (50, 500, 5)}
    # an hour with traffic but no sites goes to Other
    assert activity.usage_by_service([("2026-12-17 12:00", 2, 9, 9)], [])[0]["service"] == "Other"


def _sample(t0, seconds, rate):
    """call outbound samples every 30 s from t0 for `seconds`, `rate` bytes/s each way."""
    return [(t0 + timedelta(seconds=s), rate * 30, rate * 30) for s in range(30, seconds + 1, 30)]


def test_call_end_and_kind_from_call_traffic():
    t0 = datetime(2026, 12, 17, 14, 0, 12)
    first, last = t0.isoformat(timespec="seconds"), (t0 + timedelta(seconds=40)).isoformat(timespec="seconds")
    rows = [("2026-12-17 14:00", 1, "57.144.249.54", 3478, 3, "edgeray-wa-wasp-shv-01-fra3.facebook.com", first, last)]
    # a 7-minute voice call (~5 KB/s each way), then the node is quiet, then another call later
    samples = {1: _sample(t0, 420, 5000) + [(t0 + timedelta(minutes=40), 900_000, 900_000)]}
    (call,) = activity._merge_calls(rows, samples)
    assert call["start"] == "2026-12-17T14:00:12"
    assert call["end"] == "2026-12-17T14:07:12"
    assert call["kind"] == "voice" and call["up"] == 14 * 150_000
    # video: ~80 KB/s each way for 3 minutes (from the sample after the start on)
    (call,) = activity._merge_calls(rows, {1: _sample(t0, 180, 80_000)})
    assert call["kind"] == "video" and call["end"] == "2026-12-17T14:03:12"
    # no call traffic counted (older panel, other first outbound): the 5-minute slot as before
    (call,) = activity._merge_calls([r[:6] for r in rows])
    assert (call["start"], call["end"], call["kind"]) == ("2026-12-17T14:00:00", "2026-12-17T14:05:00", "")


def test_call_times_are_stored(db):
    t0 = NOW - timedelta(minutes=20)
    activity.add_access_lines(1, _udp("91.108.56.130:599"), now=t0)
    activity.add_access_lines(1, _udp("91.108.56.130:599"), now=t0 + timedelta(seconds=50))
    for s in range(30, 241, 30):
        activity.add_call_traffic(1, 6000 * 30, 6000 * 30, now=t0 + timedelta(seconds=s))
    activity.add_call_traffic(1, 0, 0, now=t0 + timedelta(seconds=270))  # nothing: not stored
    activity.flush(db, now=NOW)
    (call,) = activity.user_activity(13, NOW - timedelta(hours=1), NOW, path=db, now=NOW)["calls"]
    assert call["service"] == "Telegram"
    assert call["start"] == t0.isoformat(timespec="seconds")
    assert call["end"] == (t0 + timedelta(seconds=240)).isoformat(timespec="seconds")
    assert call["kind"] == "voice"
    conn = activity.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM call_traffic").fetchone()[0] == 8


def test_calls_outbound_in_the_xray_config(monkeypatch):
    import config as cfg
    from app.xray.config import XRayConfig
    monkeypatch.setattr(cfg, "USER_ACTIVITY_LOG", True)
    monkeypatch.setattr(cfg, "USER_ACTIVITY_CALL_TRAFFIC", True)
    base = {"inbounds": [{"tag": "VLESS_TCP", "protocol": "vless", "port": 2000,
                          "settings": {"clients": []}, "streamSettings": {"network": "tcp"}}],
            "outbounds": [{"protocol": "freedom", "tag": "DIRECT", "settings": {"domainStrategy": "UseIPv4"}},
                          {"protocol": "blackhole", "tag": "BLOCK"}],
            "routing": {"rules": [{"type": "field", "ip": ["geoip:private"], "outboundTag": "BLOCK"}]}}
    conf = XRayConfig(base)
    calls = [o for o in conf["outbounds"] if o["tag"] == activity.CALLS_OUTBOUND]
    assert calls == [{"protocol": "freedom", "tag": "ACTIVITY_CALLS", "settings": {"domainStrategy": "UseIPv4"}}]
    tags = [r.get("outboundTag") for r in conf["routing"]["rules"]]
    assert tags == ["API", "ACTIVITY_CALLS", "ACTIVITY_CALLS", "BLOCK"]
    assert "443" not in conf["routing"]["rules"][1]["port"].split(",")
    # copies for nodes keep it once
    assert [o["tag"] for o in conf.copy()["outbounds"]].count("ACTIVITY_CALLS") == 1
    # a config whose first outbound is not freedom (WARP, a relay ...) is left alone
    other = dict(base, outbounds=[{"protocol": "wireguard", "tag": "WARP", "settings": {}}])
    assert "ACTIVITY_CALLS" not in [o["tag"] for o in XRayConfig(other)["outbounds"]]
    monkeypatch.setattr(cfg, "USER_ACTIVITY_CALL_TRAFFIC", False)
    assert "ACTIVITY_CALLS" not in [o["tag"] for o in XRayConfig(base)["outbounds"]]


def test_outbound_stats_feed_call_traffic():
    from xray_api.stats import StatResponse
    stats = [StatResponse("DIRECT", "outbound", "uplink", 100), StatResponse("ACTIVITY_CALLS", "outbound", "uplink", 7),
             StatResponse("ACTIVITY_CALLS", "outbound", "downlink", 9)]
    api = SimpleNamespace(get_outbounds_stats=lambda reset, timeout: stats)
    calls = [0, 0]
    params = record_usages.get_outbounds_stats(api, calls)
    assert calls == [7, 9]
    assert sum(p["up"] + p["down"] for p in params) == 116  # node totals still count everything


def test_back_to_back_voice_then_video_from_real_data(db):
    """The user's real test (UTC): WhatsApp voice at 16:39, video at 16:41, no quiet time between."""
    def at(hms):
        return datetime.fromisoformat("2026-12-17T" + hms)
    wa = "57.144.245.54:3478"
    lines = ["16:39:23"] * 2 + ["16:39:25", "16:39:30", "16:39:38", "16:39:45", "16:39:53",
             "16:40:12", "16:41:38", "16:41:40", "16:41:45", "16:41:52", "16:42:00", "16:42:14"]
    for hms in lines:
        activity.add_access_lines(1, _udp(wa), now=at(hms))
    for ts, up, down in [("16:39:24", 3720, 732), ("16:39:55", 10397, 6861), ("16:40:25", 6334, 5031),
                         ("16:40:55", 8666, 4608), ("16:41:25", 18507, 7580), ("16:41:55", 187410, 156234),
                         ("16:42:24", 922502, 422664), ("16:42:54", 4866, 291890)]:
        activity.add_call_traffic(1, up, down, now=at(ts))
    activity.flush(db, now=at("16:45:00"))
    calls = activity.user_activity(13, at("16:00:00"), at("16:45:00"), path=db, now=at("16:45:00"))["calls"]
    got = [(c["kind"], c["start"][11:], c["end"][11:]) for c in calls]
    assert got == [("video", "16:41:38", "16:42:54"), ("voice", "16:39:23", "16:41:38")]


def test_one_long_call_is_not_split_by_single_lines(db):
    t0 = NOW - timedelta(minutes=30)
    for sec in (0, 1, 2, 5):                      # setup burst
        activity.add_access_lines(1, _udp("91.108.56.130:599"), now=t0 + timedelta(seconds=sec))
    for minute in (3, 6, 9):                      # the odd new flow during the call
        activity.add_access_lines(1, _udp("91.108.56.130:599"), now=t0 + timedelta(minutes=minute))
    for s in range(30, 601, 30):
        activity.add_call_traffic(1, 4000 * 30, 4000 * 30, now=t0 + timedelta(seconds=s))
    activity.flush(db, now=NOW)
    calls = activity.user_activity(13, NOW - timedelta(hours=1), NOW, path=db, now=NOW)["calls"]
    assert [(c["kind"], c["start"], c["end"]) for c in calls] == [
        ("voice", t0.isoformat(timespec="seconds"), (t0 + timedelta(seconds=600)).isoformat(timespec="seconds"))]
