#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
zeinsat-scraper
  data/matches.json        -> مباريات اليوم (فرق، شعارات، نتيجة، قنوات + الطبق)
  data/Feeds.json          -> فيدات اليوم من @pomfeed
  data/channels_cache.json -> كاش القنوات (يُبنى مرة ويُحدَّث بالجديد فقط)
تشغيل: python3 main.py [--date YYYY-MM-DD] [--limit-new 60]
"""
from __future__ import annotations
import argparse, html as html_lib, json, os, re, sys, time, unicodedata
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None
try:
    import cloudscraper
except Exception:
    cloudscraper = None

BASE = "https://www.livesoccertv.com"
RSS_URL = "https://tg.i-c-a.su/rss/pomfeed"
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CACHE_FILE = os.path.join(DATA_DIR, "channels_cache.json")
MATCHES_FILE = os.path.join(DATA_DIR, "matches.json")
FEEDS_FILE = os.path.join(DATA_DIR, "Feeds.json")

TZ_NAME = os.environ.get("APP_TZ", "Africa/Cairo")
TZ = ZoneInfo(TZ_NAME) if ZoneInfo else timezone(timedelta(hours=2))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

DELAY = float(os.environ.get("REQ_DELAY", "0.4"))
RETRIES = int(os.environ.get("REQ_RETRIES", "3"))
TIMEOUT = int(os.environ.get("REQ_TIMEOUT", "45"))
MAX_NEW_CHANNELS = int(os.environ.get("MAX_NEW_CHANNELS", "60"))
CACHE_TTL_DAYS = int(os.environ.get("CACHE_TTL_DAYS", "7"))

def log(*a): print(*a, flush=True)
def now_local(): return datetime.now(timezone.utc).astimezone(TZ)
def today_local_str(): return now_local().strftime("%Y-%m-%d")
def iso_utc(dt): return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

# ------------------------------- HTTP ------------------------------------ #
class Fetcher:
    def __init__(self):
        self.session = None
        if cloudscraper is not None:
            try:
                self.session = cloudscraper.create_scraper(
                    browser={"browser": "chrome", "platform": "windows", "mobile": False}, delay=5)
                log("[http] cloudscraper session ready")
            except Exception as exc:
                log("[http] cloudscraper init failed:", exc)
        if self.session is None:
            self.session = requests.Session()
            log("[http] fallback to plain requests session")
    def get(self, url):
        last = None
        for attempt in range(1, RETRIES + 1):
            try:
                r = self.session.get(url, headers=HEADERS, timeout=TIMEOUT)
                body = r.text or ""
                blocked = ("Just a moment" in body[:2000]) or ("cf-browser-verification" in body)
                if r.status_code == 200 and not blocked and len(body) > 2000:
                    return body
                last = f"status={r.status_code} len={len(body)} blocked={blocked}"
                log(f"[http] try{attempt} soft-fail {url} -> {last}")
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"
                log(f"[http] try{attempt} error {url} -> {last}")
            time.sleep(min(2 ** attempt, 8))
        log(f"[http] GIVE UP {url} ({last})")
        return None

# ------------------------------ نص -------------------------------- #
_WS = re.compile(r"\s+")
_LOGO_TAIL = re.compile(r"\s*\((?:live stream(?:ing)?(?: available)?|tv|ott)\)\s*$", re.I)

def clean(t): return _WS.sub(" ", (t or "").replace("\u00a0", " ")).strip()

def norm_key(name):
    s = _LOGO_TAIL.sub("", clean(name))
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"[^\w\u0600-\u06ff]+", " ", s)
    return _WS.sub(" ", s).strip()

def slug_of(href):
    m = re.search(r"/channels/([^/?#]+)/?", href or "")
    return m.group(1) if m else ""

def pos_from_text(txt):
    m = re.search(r"(\d+(?:\.\d+)?)\s*°?\s*([EW])", txt or "", re.I)
    return f"{float(m.group(1)):.1f}°{m.group(2).upper()}" if m else None

# ------------------------- جدول LiveSoccerTV ----------------------------- #
def fetch_schedule(f, date_str):
    for url in (f"{BASE}/schedules/{date_str}/", f"{BASE}/schedules/"):
        body = f.get(url)
        if body and ('class="matchrow"' in body or "data-ko=" in body):
            log(f"[schedule] ok {url} ({len(body)} bytes)")
            return url, body
    log("[schedule] failed to load any schedule page")
    return None, None

def parse_schedule(body):
    soup = BeautifulSoup(body, "lxml")
    table = soup.find("table", class_="schedules") or soup
    matches, comp = [], ""
    for tr in table.find_all("tr"):
        cls = tr.get("class") or []
        if "sortable_comp" in cls:
            a = tr.select_one("a.r_complink") or tr.select_one("td")
            comp = clean(a.get_text(" ", strip=True)) if a else comp
            continue
        ko = tr.get("data-ko")
        if not ko: continue
        link = tr.select_one("a.topmatch[href]") or tr.select_one('a[href^="/match/"]')
        if not link: continue
        title = clean(link.get("title") or link.get_text(" ", strip=True))
        sc = tr.find("score")
        raw = clean(sc.get_text(" ", strip=True)) if sc else ""
        m = re.search(r"(\d+)\s*[-–:]\s*(\d+)", raw)
        sh, sa = (int(m.group(1)), int(m.group(2))) if m else (None, None)
        live_el = tr.select_one("span.inprogress")
        minute = clean(live_el.get_text("", strip=True)) if live_el else ""
        is_live = bool(tr.select_one("span.livecell.live"))
        teams_txt = title
        if " vs " not in teams_txt.lower():
            tmp = link.get_text(" ", strip=True)
            if sc: tmp = tmp.replace(sc.get_text(" ", strip=True), " ")
            tmp = re.sub(r"\s+", " ", tmp)
            if " vs " not in tmp.lower() and " - " in tmp:
                tmp = re.sub(r"\s*[-–]\s*", " ", tmp)
            teams_txt = tmp
        mt = re.split(r"\s+vs\s+", teams_txt, flags=re.I)
        if len(mt) == 2:
            home, away = clean(mt[0]), clean(mt[1])
        else:
            parts = [p for p in re.split(r"\s{2,}", teams_txt) if p.strip()]
            home, away = (clean(parts[0]), clean(parts[1])) if len(parts) >= 2 else (clean(teams_txt), "")
        dv = tr.select_one("span.ts[dv]")
        epoch = int(dv["dv"]) / 1000.0 if (dv and dv.get("dv", "").isdigit()) else None
        ko_utc = (datetime.fromtimestamp(epoch, tz=timezone.utc) if epoch else
                  datetime.strptime(ko, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).astimezone(timezone.utc))
        logos = {}
        for img in tr.find_all("img"):
            src = img.get("src") or ""
            if "/teams/" in src or "/logos/" in src:
                key = "home" if home and norm_key(home).split(" ")[0] in src.lower() else "away"
                logos.setdefault(key, urljoin(BASE, src))
        chans, seen = [], set()
        for a in tr.select('div.channels-col a[href^="/channels/"], td.matchcol a[href^="/channels/"]'):
            href = a.get("href") or ""
            slug = slug_of(href)
            classes = a.get("class") or []
            country = ""
            if "flag" in classes:
                for c in classes:
                    if c not in ("flag", "homech", "ministream", "disable-link") and not c.startswith("flag-"):
                        country = c; break
            name = _LOGO_TAIL.sub("", clean(a.get("title") or a.get_text(" ", strip=True)))
            if not name or not slug or norm_key(name) in seen: continue
            seen.add(norm_key(name))
            chans.append({"name": name, "key": norm_key(name), "slug": slug,
                          "country": country.replace("-", " "), "page": urljoin(BASE, href)})
        matches.append({
            "id": tr.get("id") or "", "competition": comp,
            "kickoff_utc": iso_utc(ko_utc),
            "kickoff_local": ko_utc.astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
            "status": "live" if is_live else ("finished" if sh is not None else "scheduled"),
            "minute": minute,
            "home": {"name": home, "logo": logos.get("home")},
            "away": {"name": away, "logo": logos.get("away")},
            "score": {"home": sh, "away": sa, "display": f"{sh} - {sa}" if sh is not None else None},
            "match_url": urljoin(BASE, link.get("href") or ""),
            "channels": chans,
        })
    log(f"[schedule] parsed {len(matches)} matches")
    return matches

# --------------------- صفحة القناة: الأقمار والترددات --------------------- #
def parse_channel_page(body):
    soup = BeautifulSoup(body, "lxml")
    out = {"satellites": [], "logo": None}
    priority = ["/images/channels/thumbnails/", "/tt/images/channels/thumbnails/",
                "/images/channels/", "/tt/images/channels/"]
    found = {}
    for img in soup.find_all("img"):
        src = img.get("src") or ""
        if not src or "/providers/" in src or "/mini/" in src: continue
        for rank, pat in enumerate(priority):
            if pat in src:
                found.setdefault(rank, urljoin(BASE, src)); break
    if found: out["logo"] = found[min(found)]

    section = None
    for h in soup.find_all(["h2", "h3"]):
        if "satellite" in h.get_text(" ", strip=True).lower():
            section = h.find_parent("div", class_="r-section") or h.parent; break
    if section is None: return out

    cur_pos, cur_sat = "", ""
    for tr in section.find_all("tr"):
        cells = [clean(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
        if not cells or cells[0].lower() == "position": continue
        pos = pos_from_text(cells[0]) or (cells[0] if cells[0] else "")
        sat = cells[1] if len(cells) > 1 else ""
        if pos: cur_pos = pos
        if sat: cur_sat = sat
        freq_raw = cells[2] if len(cells) > 2 else ""
        if not freq_raw: continue
        m = re.match(r"(\d{4,5})\s*([HVLR])", freq_raw.replace(" ", ""), re.I)
        if m:
            freq, pol = m.group(1), m.group(2).upper()
        else:
            m2 = re.search(r"(\d{4,5})", freq_raw)
            if not m2: continue
            freq, pol = m2.group(1), ""
        srm = re.search(r"(\d{4,5})", cells[3] if len(cells) > 3 else "")
        out["satellites"].append({
            "position": cur_pos, "satellite": cur_sat,
            "frequency": freq, "polarization": pol,
            "symbol_rate": srm.group(1) if srm else "",
            "system": cells[4] if len(cells) > 4 else "",
            "encryption": cells[5] if len(cells) > 5 else "",
            "package": cells[6] if len(cells) > 6 else "",
        })
    return out

def tuning_line(t):
    sat, pos = t.get("satellite") or "", t.get("position") or ""
    if pos and pos not in sat: sat = f"{sat} ({pos})" if sat else pos
    freq, pol, sr = t.get("frequency") or "", t.get("polarization") or "", t.get("symbol_rate") or ""
    return " | ".join([p for p in [sat, (freq + (" " + pol if pol else "")).strip(),
                                   (f"SR {sr}" if sr else "")] if p])

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh: return json.load(fh)
    except Exception: return default

def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2); fh.write("\n")
    os.replace(tmp, path); log(f"[write] {path} ({os.path.getsize(path)} bytes)")

def refresh_channel(f, ch, cache):
    entry = {"name": ch["name"], "slug": ch["slug"], "country": ch["country"],
             "page": ch["page"], "logo": None, "tunings": [], "tuning_lines": [],
             "available": False, "checked_at": iso_utc(now_local())}
    body = f.get(ch["page"])
    if body:
        parsed = parse_channel_page(body)
        uniq, sig = [], set()
        for t in parsed["satellites"]:
            if not t.get("frequency") or not (t.get("satellite") or t.get("position")): continue
            s = (t["satellite"], t["position"], t["frequency"], t["polarization"], t["symbol_rate"])
            if s in sig: continue
            sig.add(s); uniq.append(t)
        entry.update(tunings=uniq, tuning_lines=[tuning_line(t) for t in uniq],
                     logo=parsed["logo"], available=bool(uniq))
    cache[ch["key"]] = entry
    return entry

# ----------------------------- الفيدات --------------------------------- #
FEED_SAT = re.compile(r"🛰️?\s*<?b?>?\s*([^<\n]+?)\s*</b>", re.U)
FEED_FREQ = re.compile(r"Frequency:?\s*<?/?b?>?\s*(\d{4,5})\s*([HVLR])\s*(\d{4,5})", re.I)
FEED_CW = re.compile(r"<code>\s*([0-9A-Fa-f]{2}(?:\s*[0-9A-Fa-f]{2}){3,7})\s*</code>")
FEED_SID = re.compile(r"ID:?\s*<?/?b?>?\s*([^<\n]+)", re.I)
FEED_QUAL = re.compile(r"Quality:?\s*<?/?b?>?\s*([^<\n]+)", re.I)
JUNK_LINE = re.compile(r"(°\s*[EW]|\bID\s*:|\bCW\b|\bBiss\b|4[:.]2[:.]\d|MPEG|DVB|8PSK|QPSK|"
                       r"\bHD\b|\bSD\b|\bKO\b|^\s*\d{4,5}\s*[HVLR]\b|Frequency|Quality|^\s*$)", re.I)

def fetch_feeds(f, date_str):
    items = []
    for url in (f"{RSS_URL}?limit=100", RSS_URL):
        try:
            r = f.session.get(url, headers=HEADERS, timeout=TIMEOUT)
        except Exception as exc:
            log("[feeds] error", url, exc); continue
        if r.status_code != 200 or "<item>" not in (r.text or ""):
            log(f"[feeds] {url} status={r.status_code}"); continue
        items = re.findall(r"<item>(.*?)</item>", r.text, re.S)
        log(f"[feeds] rss ok {url} items={len(items)}")
        if items: break
    feeds, seen = [], set()
    for it in items:
        pm = re.search(r"<pubDate>(.*?)</pubDate>", it, re.S)
        if not pm: continue
        raw = pm.group(1).strip()
        pub = None
        for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z"):
            try: pub = datetime.strptime(raw, fmt); break
            except Exception: continue
        if pub is None: continue
        pub = pub.astimezone(timezone.utc)
        if pub.astimezone(TZ).strftime("%Y-%m-%d") != date_str: continue
        dm = re.search(r"<description>(.*?)</description>", it, re.S)
        if not dm: continue
        desc = html_lib.unescape(dm.group(1))
        flat = html_lib.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", desc)))
        lines = [clean(x) for x in flat.split("\n")]
        sat_raw = ""
        m = FEED_SAT.search(desc)
        if m: sat_raw = clean(m.group(1))
        if not sat_raw:
            for ln in lines:
                if re.search(r"\d\s*°\s*[EW]", ln): sat_raw = ln; break
        fm, cm = FEED_FREQ.search(desc), FEED_CW.search(desc)
        sid = clean(FEED_SID.search(flat).group(1)) if FEED_SID.search(flat) else ""
        qual = clean(FEED_QUAL.search(flat).group(1)) if FEED_QUAL.search(flat) else ""
        tm = re.search(r"#([A-Z0-9_]+)", desc)
        bq = re.search(r"<blockquote>(.*?)</blockquote>", desc, re.S)
        block = html_lib.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", bq.group(1)))) if bq else ""
        cand = [c for c in (clean(x) for x in block.split("\n")) if c and not JUNK_LINE.search(c)]
        competition = cand[0] if cand else ""
        match_name = next((c for c in cand[1:] if re.search(r"\s(?:-|vs|–|v)\s", c, re.I)), "")
        if not match_name and len(cand) > 1: match_name = cand[1]
        if not fm and not sat_raw: continue
        fid = f"{int(pub.timestamp())}-{norm_key(sat_raw)[:20]}-{(fm.group(1) if fm else '')}"
        if fid in seen: continue
        seen.add(fid)
        feeds.append({
            "id": fid, "published_at_utc": iso_utc(pub),
            "published_at_local": pub.astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
            "category": tm.group(1) if tm else "",
            "competition": competition, "match": match_name,
            "satellite": sat_raw, "position": pos_from_text(sat_raw),
            "frequency": int(fm.group(1)) if fm else None,
            "polarization": fm.group(2).upper() if fm else None,
            "symbol_rate": int(fm.group(3)) if fm else None,
            "encryption": "BISS" if cm else "FTA/Unknown",
            "key_cw": " ".join(cm.group(1).split()).upper() if cm else None,
            "service_id": sid or None, "quality": qual or None,
            "tuning_line": " | ".join([p for p in [sat_raw,
                f"{fm.group(1)} {fm.group(2).upper()}" if fm else "",
                f"SR {fm.group(3)}" if fm else ""] if p]),
            "source": "https://t.me/pomfeed",
        })
    log(f"[feeds] parsed {len(feeds)} feeds for {date_str}")
    return feeds

# ------------------------------ main ---------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=today_local_str())
    ap.add_argument("--limit-new", type=int, default=MAX_NEW_CHANNELS)
    ap.add_argument("--no-feeds", action="store_true")
    args = ap.parse_args()

    os.makedirs(DATA_DIR, exist_ok=True)
    f, date_str = Fetcher(), args.date

    sched_url, body = fetch_schedule(f, date_str)
    matches = parse_schedule(body) if body else []

    cache_obj = load_json(CACHE_FILE, {"meta": {}, "channels": {}})
    if "channels" not in cache_obj: cache_obj = {"meta": {}, "channels": {}}
    cache = cache_obj["channels"]

    needed = {}
    for m in matches:
        for ch in m["channels"]:
            needed.setdefault(ch["key"], ch)
    stale = []
    for k, v in cache.items():
        ts = v.get("checked_at")
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(ts.replace("Z", "+00:00"))).days > CACHE_TTL_DAYS:
                stale.append(k)
        except Exception:
            stale.append(k)

    new_keys = [k for k in needed if k not in cache]
    todo = new_keys[:(args.limit_new if args.limit_new >= 0 else 10 ** 9)]
    log(f"[cache] known={len(cache)} needed={len(needed)} new={len(new_keys)} scraping={len(todo)} stale={len(stale)}")
    for i, k in enumerate(todo, 1):
        ch = needed[k]
        try:
            e = refresh_channel(f, ch, cache)
            log(f"[cache] {i}/{len(todo)} {ch['name']} -> "
                f"{'OK ' + str(len(e['tunings'])) + ' tuning(s)' if e['available'] else 'no satellite/freq'}")
        except Exception as exc:
            log("[cache] error", ch["name"], exc)
        time.sleep(DELAY)

    out, dropped, used = [], set(), set()
    for m in matches:
        chans, seen = [], set()
        for ch in m["channels"]:
            e = cache.get(ch["key"])
            if not e or not e.get("available") or not e.get("tunings"):
                dropped.add(ch["name"]); continue
            sig = tuple((t["satellite"], t["position"], t["frequency"], t["polarization"]) for t in e["tunings"])
            if (ch["key"], sig) in seen: continue
            seen.add((ch["key"], sig)); used.add(ch["key"])
            chans.append({"name": e.get("name") or ch["name"], "country": e.get("country") or ch["country"],
                          "logo": e.get("logo"), "page": e.get("page") or ch["page"],
                          "tuning_line": " ‖ ".join(e.get("tuning_lines") or []),
                          "tunings": e.get("tunings") or []})
        m2 = dict(m); m2["channels"] = chans; m2["channels_count"] = len(chans)
        out.append(m2)

    save_json(MATCHES_FILE, {
        "generated_at_utc": iso_utc(now_local()),
        "generated_at_local": now_local().strftime("%Y-%m-%d %H:%M"),
        "timezone": TZ_NAME, "date": date_str,
        "source": {"schedule": sched_url, "channel_pages": f"{BASE}/channels/<slug>/",
                   "feeds": "https://t.me/pomfeed (via tg.i-c-a.su RSS)",
                   "note": "بيانات الأقمار/الترددات من صفحة كل قناة؛ القنوات بلا قمر أو تردد تُستبعد."},
        "stats": {"matches": len(out),
                  "matches_with_channels": sum(1 for m in out if m["channels"]),
                  "channels_in_output": len(used),
                  "channels_dropped_no_sat_or_freq": len(dropped),
                  "cache_size": len(cache), "new_channels_scraped": len(todo)},
        "matches": out,
    })
    cache_obj["meta"] = {"updated_at_utc": iso_utc(now_local()), "count": len(cache),
                         "available": sum(1 for v in cache.values() if v.get("available"))}
    save_json(CACHE_FILE, cache_obj)

    if not args.no_feeds:
        feeds = fetch_feeds(f, date_str)
        save_json(FEEDS_FILE, {"generated_at_utc": iso_utc(now_local()),
                               "generated_at_local": now_local().strftime("%Y-%m-%d %H:%M"),
                               "timezone": TZ_NAME, "date": date_str,
                               "source": {"channel": "https://t.me/pomfeed", "feed": RSS_URL},
                               "count": len(feeds), "feeds": feeds})

    if not out:
        log("[main] WARNING: no matches parsed — check Cloudflare/HTML changes"); return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
