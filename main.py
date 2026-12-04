#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
zeinsat-scraper
================
يجلب:
  data/matches.json        -> مباريات اليوم (فرق، شعارات، نتيجة، قنوات ناقلة + بيانات الطبق)
  data/Feeds.json          -> فيدات اليوم من تيليجرام @pomfeed (تردد + قمر + شفرة + المباراة)
  data/channels_cache.json -> كاش القنوات (يُبنى مرة ويُحدَّث بالقنوات الجديدة فقط)

المصادر (مجانية):
  - https://www.livesoccertv.com/schedules/…
  - https://www.livesoccertv.com/channels/<slug>/
  - https://tg.i-c-a.su/rss/pomfeed          (نسخة RSS العامة من t.me/s/pomfeed)

التشغيل:
  python3 main.py                 # اليوم (بتوقيت القاهرة)
  python3 main.py --date 2026-12-03
  python3 main.py --limit-new 0   # بدون سقف للقنوات الجديدة
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

try:
    import cloudscraper
except Exception:
    cloudscraper = None

try:
    from curl_cffi import requests as curl_requests
except Exception:
    curl_requests = None

# --------------------------------------------------------------------------- #
# إعدادات
# --------------------------------------------------------------------------- #
BASE = os.environ.get("LSTV_BASE", "https://www.livesoccertv.com")
RSS_URL = "https://tg.i-c-a.su/rss/pomfeed"
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CACHE_FILE = os.path.join(DATA_DIR, "channels_cache.json")
MATCHES_FILE = os.path.join(DATA_DIR, "matches.json")
FEEDS_FILE = os.path.join(DATA_DIR, "Feeds.json")
HEALTH_FILE = os.path.join(DATA_DIR, "health.json")

TZ_NAME = os.environ.get("APP_TZ", "Africa/Cairo")
TZ = ZoneInfo(TZ_NAME) if ZoneInfo else timezone(timedelta(hours=2))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
}

DELAY = float(os.environ.get("REQ_DELAY", "0.4"))
RETRIES = int(os.environ.get("REQ_RETRIES", "3"))
TIMEOUT = int(os.environ.get("REQ_TIMEOUT", "45"))
MAX_NEW_CHANNELS = int(os.environ.get("MAX_NEW_CHANNELS", "250"))
CACHE_TTL_DAYS = int(os.environ.get("CACHE_TTL_DAYS", "7"))  # إعادة فحص القنوات القديمة بعد أسبوع


def log(*a):
    print(*a, flush=True)


def now_local() -> datetime:
    return datetime.now(timezone.utc).astimezone(TZ)


def today_local_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Fetcher:
    """جلب الصفحات مع محاولة تجاوز Cloudflare عبر عدة واجهات بالترتيب."""

    def __init__(self):
        self.proxies = None
        raw = (os.environ.get("PROXY_URL") or os.environ.get("HTTPS_PROXY")
               or os.environ.get("HTTP_PROXY") or "").strip()
        if raw:
            self.proxies = {"http": raw, "https": raw}
            log("[http] proxy enabled -> " + raw.split("@")[-1])

        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        if self.proxies:
            self.session.proxies.update(self.proxies)

        self.scraper = None
        self._order = []
        if curl_requests is not None:
            self._order.append("curl_cffi")
        if cloudscraper is not None:
            try:
                self.scraper = cloudscraper.create_scraper(
                    browser={"browser": "chrome", "platform": "windows", "mobile": False},
                    delay=5,
                )
                self._order.append("cloudscraper")
            except Exception as exc:
                log("[http] cloudscraper init failed:", exc)
        self._order.append("requests")
        self._used = None
        log("[http] backends: " + " -> ".join(self._order))

    # ------------------------- الواجهات ------------------------- #
    def _via_curl_cffi(self, url):
        r = curl_requests.get(url, impersonate="chrome", headers=HEADERS,
                              proxies=self.proxies, timeout=TIMEOUT, allow_redirects=True)
        return r.status_code, r.text

    def _via_cloudscraper(self, url):
        if not self.scraper:
            raise RuntimeError("cloudscraper not ready")
        r = self.scraper.get(url, headers=HEADERS, proxies=self.proxies, timeout=TIMEOUT)
        return r.status_code, r.text

    def _via_requests(self, url):
        r = self.session.get(url, headers=HEADERS, timeout=TIMEOUT)
        return r.status_code, r.text

    @staticmethod
    def _blocked(body):
        head = (body or "")[:3000]
        return any(k in head for k in (
            "Just a moment", "cf-browser-verification", "Attention Required",
            "Enable JavaScript and cookies", "Checking your browser"))

    def _promote(self, name):
        if name in self._order and self._order[0] != name:
            self._order.remove(name)
            self._order.insert(0, name)

    def get(self, url):
        last = None
        for attempt in range(1, RETRIES + 1):
            for name in list(self._order):
                fn = getattr(self, "_via_" + name)
                try:
                    status, body = fn(url)
                except Exception as exc:
                    last = f"{name}: {type(exc).__name__}: {exc}"
                    log(f"[http] {name} error {url} -> {last}")
                    continue
                body = body or ""
                blocked = self._blocked(body)
                if status == 200 and not blocked and len(body) > 2000:
                    if self._used != name:
                        log(f"[http] source reachable via {name}")
                        self._used = name
                    self._promote(name)
                    return body
                last = f"{name}: status={status} len={len(body)} blocked={blocked}"
                log(f"[http] try{attempt} soft-fail via {name} {url} -> {last}")
            time.sleep(min(2 ** attempt, 10))
        log(f"[http] GIVE UP {url} ({last})")
        return None


# أدوات نصية
# --------------------------------------------------------------------------- #
_WS = re.compile(r"\s+")
_LOGO_TAIL = re.compile(r"\s*\((?:live stream(?:ing)?(?: available)?|tv|ott)\)\s*$", re.I)


def clean(t: str) -> str:
    return _WS.sub(" ", (t or "").replace("\u00a0", " ")).strip()


def norm_key(name: str) -> str:
    s = clean(name).strip()
    s = _LOGO_TAIL.sub("", s)
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"[^\w\u0600-\u06ff]+", " ", s)
    return _WS.sub(" ", s).strip()


def slug_of(href: str) -> str:
    m = re.search(r"/channels/([^/?#]+)/?", href or "")
    return m.group(1) if m else ""


def pos_from_text(txt: str):
    m = re.search(r"(\d+(?:\.\d+)?)\s*°?\s*([EW])", txt or "", re.I)
    if not m:
        return None
    val = float(m.group(1))
    return f"{val:.1f}°{m.group(2).upper()}"


# --------------------------------------------------------------------------- #
# LiveSoccerTV: الجدول
# --------------------------------------------------------------------------- #
def fetch_schedule(f: Fetcher, date_str: str):
    for url in (f"{BASE}/schedules/{date_str}/", f"{BASE}/schedules/"):
        body = f.get(url)
        if body and 'class="matchrow"' in body or (body and "data-ko=" in body):
            log(f"[schedule] ok {url} ({len(body)} bytes)")
            return url, body
    log("[schedule] failed to load any schedule page")
    return None, None


def parse_schedule(body: str, date_str: str):
    soup = BeautifulSoup(body, "lxml")
    table = soup.find("table", class_="schedules") or soup
    matches = []
    comp = ""
    for tr in table.find_all("tr"):
        cls = tr.get("class") or []
        # صف البطولة
        if "sortable_comp" in cls:
            a = tr.select_one("a.r_complink") or tr.select_one("td")
            comp = clean(a.get_text(" ", strip=True)) if a else comp
            continue
        ko = tr.get("data-ko")
        if not ko:
            continue
        mid = tr.get("id") or ""
        link = tr.select_one("a.topmatch[href]") or tr.select_one('a[href^="/match/"]')
        if not link:
            continue
        title = clean(link.get("title") or link.get_text(" ", strip=True))
        # النتيجة
        sc_home = sc_away = None
        sc = tr.find("score")
        raw_score = clean(sc.get_text(" ", strip=True)) if sc else ""
        m = re.search(r"(\d+)\s*[-–:]\s*(\d+)", raw_score)
        if m:
            sc_home, sc_away = int(m.group(1)), int(m.group(2))
        # الحالة / الدقيقة
        live_el = tr.select_one("span.inprogress")
        minute = clean(live_el.get_text("", strip=True)) if live_el else ""
        is_live = bool(tr.select_one("span.livecell.live"))
        # الفرق: من العنوان أو من نص الرابط بعد إزالة النتيجة
        teams_txt = title
        if " vs " not in teams_txt.lower():
            tmp = link.get_text(" ", strip=True)
            if sc:
                tmp = tmp.replace(sc.get_text(" ", strip=True), " ")
            tmp = re.sub(r"\s+", " ", tmp)
            if " vs " not in tmp.lower() and " - " in tmp:
                # "Real Ávila 0 - 0 Getafe" -> بعد إزالة النتيجة يبقى "Real Ávila Getafe"
                tmp = re.sub(r"\s*[-–]\s*", " ", tmp)
            teams_txt = tmp
        mt = re.split(r"\s+vs\s+", teams_txt, flags=re.I)
        if len(mt) == 2:
            home, away = clean(mt[0]), clean(mt[1])
        else:
            parts = [p for p in re.split(r"\s{2,}", teams_txt) if p.strip()]
            home, away = (clean(parts[0]), clean(parts[1])) if len(parts) >= 2 else (clean(teams_txt), "")
        # التوقيت: data-ko بتوقيت الموقع، و dv = epoch ms (مطلق)
        dv = tr.select_one("span.ts[dv]")
        epoch = None
        if dv and dv.get("dv", "").isdigit():
            epoch = int(dv["dv"]) / 1000.0
        if epoch:
            ko_utc = datetime.fromtimestamp(epoch, tz=timezone.utc)
        else:
            try:
                ko_utc = datetime.strptime(ko, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).astimezone(timezone.utc)
            except Exception:
                ko_utc = None
        # الشعارات
        logos = {}
        for img in tr.find_all("img"):
            src = img.get("src") or img.get("data-src") or ""
            if "/teams/" in src or "/logos/" in src:
                src = urljoin(BASE, src)
                key = "home" if home and norm_key(home).split(" ")[0] in src.lower() else "away"
                logos.setdefault(key, src)
        # القنوات
        chans = []
        seen = set()
        for a in tr.select('div.channels-col a[href^="/channels/"], td.matchcol a[href^="/channels/"]'):
            href = a.get("href") or ""
            slug = slug_of(href)
            classes = a.get("class") or []
            country = ""
            if "flag" in classes:
                for c in classes:
                    if c not in ("flag", "homech", "ministream", "disable-link") and not c.startswith("flag-"):
                        country = c
                        break
            name = clean(a.get("title") or a.get_text(" ", strip=True))
            name = _LOGO_TAIL.sub("", name)
            if not name or not slug:
                continue
            key = norm_key(name)
            if key in seen:
                continue
            seen.add(key)
            chans.append({"name": name, "key": key, "slug": slug,
                          "country": country.replace("-", " "),
                          "page": urljoin(BASE, href)})
        matches.append({
            "id": mid,
            "competition": comp,
            "kickoff_utc": iso_utc(ko_utc) if ko_utc else None,
            "kickoff_local": ko_utc.astimezone(TZ).strftime("%Y-%m-%d %H:%M") if ko_utc else None,
            "status": "live" if is_live else ("finished" if (sc_home is not None) else "scheduled"),
            "minute": minute,
            "home": {"name": home, "logo": logos.get("home")},
            "away": {"name": away, "logo": logos.get("away")},
            "score": {"home": sc_home, "away": sc_away,
                      "display": f"{sc_home} - {sc_away}" if sc_home is not None else None},
            "match_url": urljoin(BASE, link.get("href") or ""),
            "channels": chans,
        })
    log(f"[schedule] parsed {len(matches)} matches")
    return matches


# --------------------------------------------------------------------------- #
# LiveSoccerTV: صفحة القناة -> الأقمار / الترددات
# --------------------------------------------------------------------------- #
def parse_channel_page(body: str):
    soup = BeautifulSoup(body, "lxml")
    out = {"satellites": [], "logo": None}

    # شعار القناة: الأفضل thumbnails ثم أي صورة قناة كبيرة (نتجنب mini/providers)
    priority = ["/images/channels/thumbnails/", "/tt/images/channels/thumbnails/",
                "/images/channels/", "/tt/images/channels/"]
    found = {}
    for img in soup.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        if not src or "/providers/" in src or "/mini/" in src:
            continue
        for rank, pat in enumerate(priority):
            if pat in src:
                found.setdefault(rank, urljoin(BASE, src))
                break
    if found:
        out["logo"] = found[min(found)]

    section = None
    for h in soup.find_all(["h2", "h3"]):
        if "satellite" in h.get_text(" ", strip=True).lower():
            section = h.find_parent("div", class_="r-section") or h.find_parent("div") or h.parent
            break
    if section is None:
        return out

    cur_pos, cur_sat = "", ""
    for tr in section.find_all("tr"):
        tds = tr.find_all(["td", "th"])
        cells = [clean(td.get_text(" ", strip=True)) for td in tds]
        if not cells or cells[0].lower() == "position":
            continue
        pos = pos_from_text(cells[0]) or (cells[0] if cells[0] else "")
        sat = cells[1] if len(cells) > 1 else ""
        if pos:
            cur_pos = pos
        if sat:
            cur_sat = sat
        freq_raw = cells[2] if len(cells) > 2 else ""
        if not freq_raw:
            continue
        m = re.match(r"(\d{4,5})\s*([HVLR])", freq_raw.replace(" ", ""), re.I)
        if not m:
            m2 = re.search(r"(\d{4,5})", freq_raw)
            if not m2:
                continue
            freq, pol = m2.group(1), ""
        else:
            freq, pol = m.group(1), m.group(2).upper()
        sr_raw = cells[3] if len(cells) > 3 else ""
        srm = re.search(r"(\d{4,5})", sr_raw)
        symbol = srm.group(1) if srm else ""
        out["satellites"].append({
            "position": cur_pos,
            "satellite": cur_sat,
            "frequency": freq,
            "polarization": pol,
            "symbol_rate": symbol,
            "system": cells[4] if len(cells) > 4 else "",
            "encryption": cells[5] if len(cells) > 5 else "",
            "package": cells[6] if len(cells) > 6 else "",
        })
    return out


def parse_match_channels(body: str):
    """كل قنوات المباراة من صفحة المباراة (قسم International Coverage وغيره)."""
    soup = BeautifulSoup(body, "lxml")
    blocks = soup.select("#dynamic-international-tv")
    if not blocks:
        blocks = soup.select("table.ichannels")
    if not blocks:
        blocks = [soup]
    chans, seen = [], set()
    for blk in blocks:
        for tr in blk.find_all("tr"):
            country = ""
            fl = tr.find("span", class_=lambda c: bool(c) and "flag" in c)
            if fl:
                for c in (fl.get("class") or []):
                    if c != "flag" and not c.startswith("flag-"):
                        country = c.replace("-", " ")
                        break
            for a in tr.select('a[href^="/channels/"]'):
                href = a.get("href") or ""
                slug = slug_of(href)
                if not slug or slug in seen:
                    continue
                name = _LOGO_TAIL.sub("", clean(a.get_text(" ", strip=True) or a.get("title") or ""))
                if not name:
                    continue
                seen.add(slug)
                chans.append({"name": name, "key": slug, "slug": slug,
                              "country": country, "page": urljoin(BASE, href)})
    return chans


def tuning_line(t: dict) -> str:
    sat = t.get("satellite") or ""
    pos = t.get("position") or ""
    if pos and pos not in sat:
        sat = f"{sat} ({pos})" if sat else pos
    freq = t.get("frequency") or ""
    pol = t.get("polarization") or ""
    sr = t.get("symbol_rate") or ""
    parts = [p for p in [sat, (freq + (" " + pol if pol else "")).strip(), (f"SR {sr}" if sr else "")] if p]
    return " | ".join(parts)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    log(f"[write] {path} ({os.path.getsize(path)} bytes)")


def refresh_channel(f: Fetcher, ch: dict, cache: dict) -> dict:
    key = ch["key"]
    body = f.get(ch["page"])
    entry = {
        "name": ch["name"],
        "slug": ch["slug"],
        "country": ch["country"],
        "page": ch["page"],
        "logo": None,
        "tunings": [],
        "tuning_lines": [],
        "available": False,
        "checked_at": iso_utc(now_local()),
    }
    if body:
        parsed = parse_channel_page(body)
        tunings = [t for t in parsed["satellites"] if t.get("frequency") and (t.get("satellite") or t.get("position"))]
        # إزالة التكرار (نفس القمر + نفس التردد + نفس الاستقطاب)
        uniq, sig = [], set()
        for t in tunings:
            s = (t["satellite"], t["position"], t["frequency"], t["polarization"], t["symbol_rate"])
            if s in sig:
                continue
            sig.add(s)
            uniq.append(t)
        entry["tunings"] = uniq
        entry["tuning_lines"] = [tuning_line(t) for t in uniq]
        entry["logo"] = parsed["logo"]
        entry["available"] = bool(uniq)
    cache[key] = entry
    return entry


# --------------------------------------------------------------------------- #
# الفيدات: pomfeed
# --------------------------------------------------------------------------- #
FEED_SAT = re.compile(r"🛰️?\s*<?b?>?\s*([^<\n]+?)\s*</b>", re.U)
FEED_FREQ = re.compile(r"Frequency:?\s*<?/?b?>?\s*(\d{4,5})\s*([HVLR])\s*(\d{4,5})", re.I)
FEED_CW = re.compile(r"<code>\s*([0-9A-Fa-f]{2}(?:\s*[0-9A-Fa-f]{2}){3,7})\s*</code>")
FEED_SID = re.compile(r"ID:?\s*<?/?b?>?\s*([^<\n]+)", re.I)
FEED_QUAL = re.compile(r"Quality:?\s*<?/?b?>?\s*([^<\n]+)", re.I)
JUNK_LINE = re.compile(
    r"(°\s*[EW]|\bID\s*:|\bCW\b|\bBiss\b|4[:.]2[:.]\d|MPEG|DVB|8PSK|QPSK|\bHD\b|\bSD\b|\bKO\b|"
    r"^\s*\d{4,5}\s*[HVLR]\b|Frequency|Quality|^\s*$)", re.I)


def fetch_feeds(f: Fetcher, date_str: str):
    items = []
    for url in (f"{RSS_URL}?limit=100", RSS_URL):
        r = None
        try:
            r = f.session.get(url, headers=HEADERS, timeout=TIMEOUT)
        except Exception as exc:
            log("[feeds] error", url, exc)
            continue
        if r.status_code != 200 or "<item>" not in (r.text or ""):
            log(f"[feeds] {url} -> status={r.status_code} len={len(r.text or '')}")
            continue
        items = re.findall(r"<item>(.*?)</item>", r.text, re.S)
        log(f"[feeds] rss ok {url} items={len(items)}")
        if items:
            break
    feeds, seen = [], set()
    for it in items:
        pm = re.search(r"<pubDate>(.*?)</pubDate>", it, re.S)
        pub = None
        if pm:
            raw = pm.group(1).strip()
            for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z"):
                try:
                    pub = datetime.strptime(raw, fmt)
                    break
                except Exception:
                    continue
        if pub is None:
            continue
        pub = pub.astimezone(timezone.utc)
        if pub.astimezone(TZ).strftime("%Y-%m-%d") != date_str:
            continue
        dm = re.search(r"<description>(.*?)</description>", it, re.S)
        if not dm:
            continue
        desc = html_lib.unescape(dm.group(1))
        flat = re.sub(r"<br\s*/?>", "\n", desc)
        flat = re.sub(r"<[^>]+>", "", flat)
        flat = html_lib.unescape(flat)
        lines = [clean(x) for x in flat.split("\n")]

        sat_raw = ""
        m = FEED_SAT.search(desc)
        if m:
            sat_raw = clean(m.group(1))
        if not sat_raw:
            for ln in lines:
                if "°" in ln and re.search(r"\d\s*°\s*[EW]", ln):
                    sat_raw = ln
                    break
        fm = FEED_FREQ.search(desc)
        cm = FEED_CW.search(desc)
        sid = clean(FEED_SID.search(flat).group(1)) if FEED_SID.search(flat) else ""
        qual = clean(FEED_QUAL.search(flat).group(1)) if FEED_QUAL.search(flat) else ""
        tm = re.search(r"#([A-Z0-9_]+)", desc)
        category = tm.group(1) if tm else ""
        # blockquote: البطولة + المباراة
        bq = re.search(r"<blockquote>(.*?)</blockquote>", desc, re.S)
        block = ""
        if bq:
            b = re.sub(r"<br\s*/?>", "\n", bq.group(1))
            block = html_lib.unescape(re.sub(r"<[^>]+>", "", b))
        cand = [clean(x) for x in block.split("\n")]
        cand = [c for c in cand if c and not JUNK_LINE.search(c)]
        competition = cand[0] if cand else ""
        match_name = ""
        for c in cand[1:]:
            if re.search(r"\s(?:-|vs|–|v)\s", c, re.I):
                match_name = c
                break
        if not match_name and len(cand) > 1:
            match_name = cand[1]
        if not fm and not sat_raw:
            continue
        feed_id = f"{int(pub.timestamp())}-{norm_key(sat_raw)[:20]}-{(fm.group(1) if fm else '')}"
        if feed_id in seen:
            continue
        seen.add(feed_id)
        feeds.append({
            "id": feed_id,
            "published_at_utc": iso_utc(pub),
            "published_at_local": pub.astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
            "category": category,
            "competition": competition,
            "match": match_name,
            "satellite": sat_raw,
            "position": pos_from_text(sat_raw),
            "frequency": int(fm.group(1)) if fm else None,
            "polarization": fm.group(2).upper() if fm else None,
            "symbol_rate": int(fm.group(3)) if fm else None,
            "encryption": "BISS" if cm else "FTA/Unknown",
            "key_cw": " ".join(cm.group(1).split()).upper() if cm else None,
            "service_id": sid or None,
            "quality": qual or None,
            "tuning_line": " | ".join([p for p in [
                sat_raw,
                f"{fm.group(1)} {fm.group(2).upper()}" if fm else "",
                f"SR {fm.group(3)}" if fm else ""] if p]),
        })
    for x in feeds:
        x.pop("id", None)
        x.pop("source", None)
    log(f"[feeds] parsed {len(feeds)} feeds for {date_str}")
    return feeds


def write_feeds(f: Fetcher, date_str: str):
    """كتابة Feeds.json (بدون id/source لا على مستوى الفيد ولا على مستوى الملف)."""
    feeds = fetch_feeds(f, date_str)
    save_json(FEEDS_FILE, {
        "generated_at_utc": iso_utc(now_local()),
        "generated_at_local": now_local().strftime("%Y-%m-%d %H:%M"),
        "timezone": TZ_NAME,
        "date": date_str,
        "count": len(feeds),
        "feeds": feeds,
    })
    return feeds


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=today_local_str())
    ap.add_argument("--limit-new", type=int, default=MAX_NEW_CHANNELS)
    ap.add_argument("--no-feeds", action="store_true")
    ap.add_argument("--no-match-pages", action="store_true",
                    help="تعطيل قراءة صفحة المباراة (قنوات الشاشة الرئيسية فقط)")
    ap.add_argument("--strict", action="store_true",
                    help="إرجاع كود فشل (2) لو لم تُجلب أي مباراة")
    args = ap.parse_args()

    os.makedirs(DATA_DIR, exist_ok=True)
    f = Fetcher()
    date_str = args.date

    # ---------- المباريات ----------
    sched_url, body = fetch_schedule(f, date_str)
    matches = parse_schedule(body, date_str) if body else []

    # لو صفر مباريات: المصدر محجوب أو الصفحة تغيّرت -> نحفظ القديم ولا نمحوه
    if not matches:
        return fail_soft(args, date_str, f, sched_url)

    # ---------- توسيع القنوات من صفحة كل مباراة ----------
    for m in matches:
        base = list(m["channels"])
        before = len(base)
        extra = []
        url = (m.get("match_url") or "").split("#")[0]
        if url and not args.no_match_pages:
            body_m = f.get(url)
            if body_m:
                extra = parse_match_channels(body_m)
        merged, seen_slug = [], set()
        for ch in base + extra:
            k = ch["slug"]
            if not k or k in seen_slug:
                continue
            seen_slug.add(k)
            ch["key"] = k
            merged.append(ch)
        m["channels"] = merged
        m["_candidates"] = len(merged)
        log(f"[match] {m['home']['name']} vs {m['away']['name']}: {before} -> {len(merged)} channels")
        time.sleep(DELAY)

    cache_obj = load_json(CACHE_FILE, {"meta": {}, "channels": {}})
    if "channels" not in cache_obj:
        cache_obj = {"meta": {}, "channels": {}}
    cache = cache_obj["channels"]

    # ---------- القنوات: من الكاش أو سحب جديد ----------
    needed = {}
    for m in matches:
        for ch in m["channels"]:
            needed.setdefault(ch["key"], ch)
    stale = []
    for k, v in cache.items():
        ts = v.get("checked_at")
        if not ts:
            stale.append(k)
            continue
        try:
            d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - d).days > CACHE_TTL_DAYS:
                stale.append(k)
        except Exception:
            stale.append(k)

    new_keys = [k for k in needed if k not in cache]
    budget = args.limit_new if args.limit_new >= 0 else 10 ** 9
    todo = new_keys[:budget]
    log(f"[cache] known={len(cache)} needed={len(needed)} new={len(new_keys)} scraping={len(todo)} stale={len(stale)}")
    for i, k in enumerate(todo, 1):
        ch = needed[k]
        try:
            e = refresh_channel(f, ch, cache)
            log(f"[cache] {i}/{len(todo)} {ch['name']} -> {'OK ' + str(len(e['tunings'])) + ' tuning(s)' if e['available'] else 'no satellite/freq'}")
        except Exception as exc:
            log("[cache] error", ch["name"], exc)
        time.sleep(DELAY)

    # ---------- بناء الناتج ----------
    out_matches, dropped, used = [], set(), set()
    for m in matches:
        chans, seen = [], set()
        for ch in m["channels"]:
            e = cache.get(ch["key"])
            if not e or not e.get("available") or not e.get("tunings"):
                dropped.add(ch["name"])
                continue
            sig = tuple((t["satellite"], t["position"], t["frequency"], t["polarization"]) for t in e["tunings"])
            if (ch["key"], sig) in seen:
                continue
            seen.add((ch["key"], sig))
            used.add(ch["key"])
            chans.append({
                "name": e.get("name") or ch["name"],
                "country": e.get("country") or ch["country"],
                "logo": e.get("logo"),
                "page": e.get("page") or ch["page"],
                "tuning_line": " ‖ ".join(e.get("tuning_lines") or []),
                "tunings": e.get("tunings") or [],
            })
        m2 = dict(m)
        m2.pop("match_url", None)
        m2.pop("_candidates", None)
        m2["channels_count"] = len(chans)
        m2["channels"] = chans
        out_matches.append(m2)

    result = {
        "generated_at_utc": iso_utc(now_local()),
        "generated_at_local": now_local().strftime("%Y-%m-%d %H:%M"),
        "timezone": TZ_NAME,
        "date": date_str,
        "stats": {
            "matches": len(out_matches),
            "matches_with_channels": sum(1 for m in out_matches if m["channels"]),
            "channels_in_output": len(used),
            "channels_dropped_no_sat_or_freq": len(dropped),
            "cache_size": len(cache),
            "new_channels_scraped": len(todo),
            "channel_candidates": sum(m.get("_candidates", 0) for m in matches),
        },
        "matches": out_matches,
    }
    save_json(MATCHES_FILE, result)
    cache_obj["meta"] = {
        "updated_at_utc": iso_utc(now_local()),
        "count": len(cache),
        "available": sum(1 for v in cache.values() if v.get("available")),
    }
    save_json(CACHE_FILE, cache_obj)

    # ---------- الفيدات ----------
    if not args.no_feeds:
        write_feeds(f, date_str)

    if not out_matches:
        log("[main] WARNING: no matches parsed — check Cloudflare/HTML changes")
        return 1
    return 0


def fail_soft(args, date_str, f, sched_url):
    """فشل المصدر: نحفظ آخر بيانات سليمة ولا نكتب ملفًا فارغًا."""
    prev = load_json(MATCHES_FILE, None)
    prev_stats = (prev or {}).get("stats") or {}
    save_json(HEALTH_FILE, {
        "generated_at_utc": iso_utc(now_local()),
        "date": date_str,
        "status": "source_blocked_or_html_changed",
        "url_tried": sched_url or f"{BASE}/schedules/{date_str}/",
        "matches_parsed": 0,
        "kept_previous_file": bool(prev),
        "kept_previous_matches": prev_stats.get("matches"),
        "kept_previous_generated_at_utc": (prev or {}).get("generated_at_utc"),
        "remedy": "PROXY_URL (residential) أو self-hosted runner أو cf_clearance cookie",
    })
    log("[main] WARNING: 0 matches parsed (source blocked or HTML changed)")
    if prev:
        log(f"[main] kept previous matches.json: matches={prev_stats.get('matches')} "
            f"generated={prev.get('generated_at_utc')}")
    else:
        log("[main] no previous matches.json to keep")
    log("[main] matches.json NOT overwritten")
    if not args.no_feeds:
        write_feeds(f, date_str)
    return 2 if args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
