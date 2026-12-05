"""收集工商時報「即時」各分類新聞，累積成新聞庫 state/pool.json。

工商時報每個分類的 RSS 只列最新 15 則，熱門分類幾個小時就會被洗掉，
所以排程每 15 分鐘收集一次，把看過的新聞都存下來，早上再從新聞庫挑選。

用法：python -m podcast.ctee   （收集一次並存檔）
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import config

log = logging.getLogger(__name__)
TW = ZoneInfo(config.TIMEZONE)
ROOT = Path(__file__).resolve().parent.parent
POOL = ROOT / "state" / "pool.json"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
ID_RE = re.compile(r"/news/(\d{8,})-(\d+)")


def _clean(text: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()


def _parse_time(s: str) -> datetime | None:
    """工商時報的時間像 2026-12-05T11:42:32（沒有時區，是台灣時間）；也支援 RFC822 與帶時區的 ISO。"""
    s = (s or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        from email.utils import parsedate_to_datetime
        try:
            dt = parsedate_to_datetime(s)
        except Exception:  # noqa: BLE001
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TW)
    return dt.astimezone(TW)


def _get(url: str, retries: int = 3) -> bytes | None:
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=20)
            r.raise_for_status()
            return r.content
        except Exception as e:  # noqa: BLE001
            log.warning("抓取失敗 %s（第 %d 次）：%s", url, attempt, e)
            time.sleep(2 * attempt)
    return None


def parse_rss(raw: bytes, slug: str) -> list[dict]:
    items = []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        log.warning("%s RSS 格式錯誤：%s", slug, e)
        return []
    for it in root.iter("item"):
        title = _clean(it.findtext("title", ""))
        link = (it.findtext("link", "") or "").strip()
        pub = _parse_time(it.findtext("pubDate", ""))
        m = ID_RE.search(link)
        if not (title and m and pub):
            continue
        items.append({"id": f"{m.group(1)}-{m.group(2)}", "title": title,
                      "summary": _clean(it.findtext("description", ""))[:400],
                      "link": link, "published": pub.isoformat(), "cats": [slug]})
    return items


def parse_sitemap(raw: bytes, code_map: dict[str, str]) -> list[dict]:
    """解析當日新聞網站地圖；用網址尾碼（例如 -430104）對照已知分類。認不出分類的略過。"""
    items = []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    for url in root.iter():
        if not url.tag.endswith("}url") and url.tag != "url":
            continue
        loc = title = date = ""
        for el in url.iter():
            tag = el.tag.split("}")[-1]
            if tag == "loc" and not loc:
                loc = (el.text or "").strip()
            elif tag == "title":
                title = _clean(el.text or "")
            elif tag in ("publication_date", "lastmod") and not date:
                date = el.text or ""
        m = ID_RE.search(loc)
        pub = _parse_time(date)
        if not (m and title and pub):
            continue
        slug = code_map.get(m.group(2))
        if slug:
            items.append({"id": f"{m.group(1)}-{m.group(2)}", "title": title, "summary": "",
                          "link": loc, "published": pub.isoformat(), "cats": [slug]})
    return items


def merge(pool: dict[str, dict], items: list[dict]) -> int:
    added = 0
    for it in items:
        old = pool.get(it["id"])
        if old is None:
            pool[it["id"]] = it
            added += 1
        else:
            old["cats"] = sorted(set(old["cats"]) | set(it["cats"]))
            if len(it.get("summary", "")) > len(old.get("summary", "")):
                old["summary"] = it["summary"]
    return added


def learn_codes(pool: dict[str, dict]) -> dict[str, str]:
    """從 RSS 收到的新聞學習「網址尾碼 → 分類」的對照（只採用 90% 以上一致的尾碼）。"""
    by_code: dict[str, Counter] = {}
    for it in pool.values():
        code = it["id"].split("-")[-1]
        for c in it["cats"]:
            by_code.setdefault(code, Counter())[c] += 1
    result = {}
    for code, cnt in by_code.items():
        slug, n = cnt.most_common(1)[0]
        if n >= 3 and n / sum(cnt.values()) >= 0.9:
            result[code] = slug
    return result


def prune(pool: dict[str, dict], now: datetime) -> None:
    cutoff = now - timedelta(days=config.POOL_KEEP_DAYS)
    for k in [k for k, v in pool.items() if datetime.fromisoformat(v["published"]) < cutoff]:
        del pool[k]


def load() -> dict[str, dict]:
    if POOL.exists():
        try:
            return json.loads(POOL.read_text("utf-8"))
        except Exception as e:  # noqa: BLE001
            log.error("新聞庫讀取失敗，重新建立：%s", e)
    return {}


def save(pool: dict[str, dict]) -> None:
    POOL.parent.mkdir(exist_ok=True)
    POOL.write_text(json.dumps(pool, ensure_ascii=False, indent=0, sort_keys=True), "utf-8")


def collect(pool: dict[str, dict] | None = None, now: datetime | None = None,
            fetch=_get, use_sitemap: bool = True) -> dict[str, dict]:
    pool = load() if pool is None else pool
    now = now or datetime.now(TW)
    total = 0
    for slug, name in config.CTEE_CATEGORIES.items():
        raw = fetch(config.CTEE_RSS.format(slug=slug))
        items = parse_rss(raw, slug) if raw else []
        n = merge(pool, items)
        total += n
        log.info("工商時報／%s：RSS %d 則，新增 %d 則", name, len(items), n)
    if use_sitemap and config.CTEE_SITEMAP:
        raw = fetch(config.CTEE_SITEMAP)
        if raw:
            items = parse_sitemap(raw, learn_codes(pool))
            n = merge(pool, items)
            total += n
            log.info("網站地圖：可分類 %d 則，新增 %d 則", len(items), n)
    prune(pool, now)
    log.info("本次新增 %d 則，新聞庫共 %d 則", total, len(pool))
    return pool


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    save(collect())


if __name__ == "__main__":
    main()
