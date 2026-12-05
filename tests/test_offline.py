"""離線測試：不連網、不呼叫 AI，驗證新聞庫、分類統整、則數控制、兩個訂閱檔。
執行：python -m pytest tests -q
"""
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import config
from podcast import ctee, main, speech, summarize

TW = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 8, 5, 30, tzinfo=TW)   # 週二


def rss(slug, items):
    body = "".join(
        f"<item><title><![CDATA[{t}]]></title><link>https://www.ctee.com.tw/news/{nid}-{code}</link>"
        f"<description><![CDATA[{t}的內容摘要，" + "細節" * 20 + f"]]></description><pubDate>{p:%Y-%m-%dT%H:%M:%S}</pubDate></item>"
        for t, nid, code, p in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>工商時報 {slug}</title>{body}</channel></rss>'.encode()


def test_rss_parse_naive_time_is_taipei():
    raw = rss("policy", [("台灣出口創新高", "20261208700012", "430104", datetime(2026, 12, 8, 8, 6, 30))])
    it = ctee.parse_rss(raw, "policy")[0]
    assert it["published"] == "2026-12-08T08:06:30+08:00", "沒有時區的時間要視為台灣時間"
    assert it["id"] == "20261208700012-430104" and it["cats"] == ["policy"]


def test_pool_merge_prune_and_sitemap():
    pool = {}
    a = ctee.parse_rss(rss("policy", [("稅務新聞", "20261208700001", "430103", datetime(2026, 12, 8, 1))]), "policy")
    b = ctee.parse_rss(rss("p-tax", [("稅務新聞", "20261208700001", "430103", datetime(2026, 12, 8, 1))]), "p-tax")
    assert ctee.merge(pool, a) == 1 and ctee.merge(pool, b) == 0
    assert pool["20261208700001-430103"]["cats"] == ["p-tax", "policy"], "同一篇出現在兩個分類要合併"
    old = ctee.parse_rss(rss("stock", [("舊聞", "20261201700001", "430201", datetime(2026, 12, 1, 1))]), "stock")
    ctee.merge(pool, old)
    ctee.prune(pool, NOW)
    assert "20261201700001-430201" not in pool, "超過保留天數要刪除"
    # 網站地圖：用學到的尾碼對照分類
    for i in range(3):
        ctee.merge(pool, ctee.parse_rss(rss("house", [(f"房市{i}", f"2026120870010{i}", "430601", datetime(2026, 12, 8, 2))]), "house"))
    sm = (b'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
          b'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"><url>'
          b'<loc>https://www.ctee.com.tw/news/20261208700200-430601</loc><news:news><news:publication_date>'
          b'2026-12-08T03:00:00+08:00</news:publication_date><news:title>\xe6\x96\xb0\xe6\xa1\x88</news:title></news:news></url>'
          b'<url><loc>https://www.ctee.com.tw/news/20261208700201-999999</loc><news:news><news:publication_date>'
          b'2026-12-08T03:00:00+08:00</news:publication_date><news:title>x</news:title></news:news></url></urlset>')
    items = ctee.parse_sitemap(sm, ctee.learn_codes(pool))
    assert [i["cats"] for i in items] == [["house"]], "認得的尾碼歸類，認不得的略過"


WORDS = list("甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥天地玄黃宇宙洪荒日月盈昃辰宿列張寒來暑往秋收冬藏閏餘成歲律呂調陽雲騰致雨露結為霜金生麗水玉出崑岡劍號巨闕珠稱夜光果珍李柰菜重芥薑海鹹河淡鱗潛羽翔")


def title_for(k):
    import random
    r = random.Random(k)
    return "".join(r.sample(WORDS, 14))


def make_pool(n_per_cat=30):
    pool = {}
    k = 0
    for slug in config.CTEE_CATEGORIES:
        items = []
        for i in range(n_per_cat):
            k += 1
            items.append((title_for(k), f"20261208{k:06d}", "43" + str(hash(slug) % 9000 + 1000),
                          NOW - timedelta(hours=1 + i % 20)))
        ctee.merge(pool, ctee.parse_rss(rss(slug, items), slug))
    return pool


def test_build_candidates_order_and_dedupe():
    pool = make_pool(5)
    # 同一事件兩篇（標題幾乎一樣）→ 統整成一則
    ctee.merge(pool, ctee.parse_rss(rss("stock", [("台積電法說會釋出樂觀展望 外資調升目標價", "20261208900001", "430201", NOW - timedelta(hours=2)),
                                                  ("台積電法說會釋出樂觀展望，外資調升目標價", "20261208900002", "430202", NOW - timedelta(hours=3))]), "stock"))
    show = config.SHOWS["invest"]
    stories, ids = main.build_candidates(pool, show, NOW - timedelta(hours=24))
    order = [s for s, _ in show["sections"]]
    kinds = [st.kind for st in stories]
    assert kinds == sorted(kinds, key=order.index), "候選新聞要依節目的分類順序排列"
    assert set(kinds) == set(order), "財經節目只取要聞、產業、科技、證券"
    tsmc = [s for s in stories if "台積電法說" in s.title]
    assert len(tsmc) == 1 and len(tsmc[0].items) == 2
    est_stories, _ = main.build_candidates(pool, config.SHOWS["estate"], NOW - timedelta(hours=24))
    assert {s.kind for s in est_stories} == {"world", "finance", "p-tax", "house"}


def fake_call_factory(fraction=0.5):
    calls = {"n": 0}

    def call(prompt):
        calls["n"] += 1
        if '"watch"' in prompt:
            return json.dumps({"watch": ["留意央行理監事會"]}, ensure_ascii=False)
        avail = [int(m) for m in re.findall(r"^(\d+)\|", prompt, flags=re.M)]
        need = int(re.search(r"至少 (\d+) 則", prompt).group(1))
        give = avail[: max(1, int(need * fraction))]
        items = [{"ids": [i], "text": f"第{i}則播報內容。"} for i in give]
        items.append({"ids": [], "text": "編造的新聞"})
        items.append({"ids": [give[0]], "text": "重複的新聞"})
        items.append({"ids": [99999], "text": "不存在的編號"})
        return json.dumps({"items": items}, ensure_ascii=False)
    return call, calls


def test_summarize_counts_order_and_safety():
    pool = make_pool(30)
    for key, show in config.SHOWS.items():
        stories, ids = main.build_candidates(pool, show, NOW - timedelta(hours=24))
        call, calls = fake_call_factory(0.5)
        brief = summarize.summarize(show, stories, ids, NOW, "weekday", call=call, pause=0)
        for slug, need in show["sections"]:
            assert brief.counts[slug] >= min(need, len(ids[slug])), (key, slug, brief.counts)
        s = brief.script
        assert "編造" not in s and "重複" not in s and "不存在" not in s
        names = [config.CTEE_CATEGORIES[x] for x, _ in show["sections"]]
        pos = [s.index(f"是{n}。") for n in names]
        assert pos == sorted(pos), f"{key} 段落順序錯誤"
        assert s.startswith("早安") and show["title"] in s and show["watch_title"] in s
        used = [i for it in brief.items for i in it.ids]
        assert len(used) == len(set(used))
        # 每段 AI 只能從自己分類的新聞挑
        for it in brief.items:
            assert all(stories[i - 1].kind == it.section for i in it.ids)


def test_no_publish_when_ai_down():
    pool = make_pool(30)
    show = config.SHOWS["invest"]
    stories, ids = main.build_candidates(pool, show, NOW - timedelta(hours=24))

    def dead(prompt):
        raise RuntimeError("Gemini 全部失敗：429 per day")
    with pytest.raises(RuntimeError):
        summarize.summarize(show, stories, ids, NOW, "weekday", call=dead, pause=0)


def test_plan(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "STATE_DIR", tmp_path)
    at = lambda h, m: NOW.replace(hour=h, minute=m)
    assert main.plan(at(3, 0), "cron") == [], "清晨時段外不產生"
    assert main.plan(at(5, 30), "cron") == ["invest", "estate"]
    (tmp_path / "episodes.json").write_text(json.dumps([{"file": "2026-12-08.mp3"}]))
    assert main.plan(at(6, 0), "cron") == ["estate"], "已產生的不重複產生"
    assert main.plan(at(10, 0), "cron") == []
    assert main.plan(at(10, 0), "auto") == ["invest", "estate"], "手動執行一律產生"


def test_full_run_two_feeds(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "SITE", tmp_path / "site")
    monkeypatch.setattr(main, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(main, "ERRORS", tmp_path / "errors.txt")
    monkeypatch.setattr(ctee, "POOL", tmp_path / "state" / "pool.json")
    monkeypatch.setattr(summarize.time, "sleep", lambda s: None)
    pool = make_pool(30)

    def fake_synth(script, out, voice, rate):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=3",
                        "-b:a", "48k", str(out), "-y"], check=True)
        return "fake"

    call, _ = fake_call_factory(0.9)
    site = "https://sandy.github.io/sandynews-Podcasd"
    for day in (NOW - timedelta(days=1), NOW):
        main.run(day, "weekday", site, pool=pool, call=call, synth=fake_synth,
                 restore=lambda eps, url, show: eps)
    inv = ET.fromstring((tmp_path / "site" / "feed.xml").read_text("utf-8"))
    est = ET.fromstring((tmp_path / "site" / "estate" / "feed.xml").read_text("utf-8"))
    assert inv.find("./channel/title").text == "Sandy Podcast"
    assert est.find("./channel/title").text == "Sandy 房產財經"
    assert len(inv.findall("./channel/item")) == 2 and len(est.findall("./channel/item")) == 2
    assert inv.find("./channel/item/enclosure").get("url") == f"{site}/episodes/2026-12-08.mp3"
    assert est.find("./channel/item/enclosure").get("url") == f"{site}/estate/episodes/2026-12-08.mp3"
    assert "原始出處" in est.find("./channel/item/description").text
    assert (tmp_path / "site" / "cover_estate.png").exists()
    # 只產生其中一個節目時，另一個節目的集數要保留
    main.run(NOW, "weekday", site, only=["estate"], pool=pool, call=call, synth=fake_synth,
             restore=lambda eps, url, show: eps)
    inv2 = ET.fromstring((tmp_path / "site" / "feed.xml").read_text("utf-8"))
    assert len(inv2.findall("./channel/item")) == 2


def test_normalize():
    n = speech.normalize
    assert n("台積電(2330)上漲") == "台積電，代號二三三零，上漲"
    assert n("2026年Q3 EPS 4.25元") == "二零二六年第三季 每股盈餘 4.25元"
    assert n("漲2.5%，跌-1.2%") == "漲百分之2.5，跌負百分之1.2"
    assert n("12/8盤前") == "12月8日盤前"
