"""每日主程式：從新聞庫挑新聞 → AI 摘要 → 轉語音 → 更新兩個 Podcast 的訂閱檔。

用法：
  python -m podcast.main          產生節目（SHOWS 環境變數指定要產生哪些，預設全部）
  python -m podcast.main --plan   判斷現在要不要產生節目（給排程用，輸出 generate= 與 shows=）
環境變數：
  GEMINI_API_KEY / ANTHROPIC_API_KEY   至少一個
  LLM_PROVIDER   gemini（預設）或 claude
  SITE_URL       GitHub Pages 網址（由排程自動帶入）
  MODE           cron（外部排程，只在早上時段補產生）、auto（手動，立即產生）、weekday、monday
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from mutagen.mp3 import MP3

import config
from podcast import ctee, feed, speech, summarize
from podcast.fetch import NewsItem, Story, norm, similar

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "state"
SITE = ROOT / "site"
ERRORS = ROOT / "errors.txt"
TW = ZoneInfo(config.TIMEZONE)
log = logging.getLogger("podcast")


def window(now: datetime, mode: str) -> datetime:
    if mode == "monday":   # 上週五 05:00 起
        return (now - timedelta(days=(now.weekday() - 4) % 7 or 7)).replace(
            hour=5, minute=0, second=0, microsecond=0)
    return now - timedelta(hours=24)


def state_path(show: dict) -> Path:
    return STATE_DIR / show["state"]


def load_state(show: dict) -> list[dict]:
    p = state_path(show)
    return json.loads(p.read_text("utf-8")) if p.exists() else []


def has_today(show: dict, now: datetime) -> bool:
    fname = f"{now:%Y-%m-%d}.mp3"
    return any(e["file"] == fname for e in load_state(show))


def plan(now: datetime, mode: str) -> list[str]:
    """回傳現在需要產生的節目代號。

    auto / cron / schedule（排程與預設）：只在早上時段內、且今天還沒產生的節目才產生；其他時間只收集新聞。
      → 不論排程每天觸發一次或每 15 分鐘一次都安全，不會重複產生。
    weekday / monday（手動指定）：立即重新產生兩個節目。
    """
    if mode in ("weekday", "monday"):
        return list(config.SHOWS)
    start, end = config.GENERATE_WINDOW
    if not (start <= now.strftime("%H:%M") < end):
        return []
    return [k for k, s in config.SHOWS.items() if not has_today(s, now)]


def build_candidates(pool: dict[str, dict], show: dict, since: datetime):
    """從新聞庫取出這個節目的新聞：依分類順序歸類，相似標題統整成一則。"""
    order = [s for s, _ in show["sections"]]
    rows = []
    for it in pool.values():
        pub = datetime.fromisoformat(it["published"])
        if pub < since:
            continue
        sec = next((s for s in order if s in it["cats"]), None)
        if sec:
            rows.append((order.index(sec), pub, it, sec))
    rows.sort(key=lambda r: (r[0], -r[1].timestamp()))

    stories: list[Story] = []
    keys: list[str] = []
    for _, pub, it, sec in rows:
        ni = NewsItem("工商時報", config.CTEE_CATEGORIES[sec], sec, it["title"], it.get("summary", ""),
                      it["link"], pub)
        k = norm(it["title"])
        for idx, sk in enumerate(keys):   # 標題高度相似（同一事件）→ 統整
            if similar(k, sk) >= 0.6:
                st = stories[idx]
                st.items.append(ni)
                if len(ni.summary) > len(st.summary):
                    st.summary = ni.summary
                break
        else:
            stories.append(Story(it["title"], ni.summary, sec, pub, [ni]))
            keys.append(k)

    section_ids: dict[str, list[int]] = {s: [] for s in order}
    for n, st in enumerate(stories, 1):
        section_ids[st.kind].append(n)
    return stories, section_ids


def show_notes(script: str, stories: list[Story], items) -> str:
    lines = []
    for k, it in enumerate(items, 1):
        s = stories[it.ids[0] - 1]
        lines.append(f"{k}. 【{config.CTEE_CATEGORIES[s.kind]}】{s.title} {s.items[0].link}")
    return f"{script}\n\n——\n各則新聞的原始出處（工商時報）：\n" + "\n".join(lines)


def restore_previous(episodes: list[dict], site_url: str, show: dict) -> list[dict]:
    """從現有的 GitHub Pages 把舊集數的 MP3 下載回來（Pages 每次部署會整站替換）。"""
    kept = []
    base = feed.show_base(site_url, show)
    d = SITE / show["path"] / "episodes" if show["path"] else SITE / "episodes"
    d.mkdir(parents=True, exist_ok=True)
    for ep in episodes:
        try:
            r = requests.get(f"{base}/episodes/{ep['file']}", timeout=60)
            r.raise_for_status()
            (d / ep["file"]).write_bytes(r.content)
            kept.append(ep)
        except Exception as e:  # noqa: BLE001
            log.warning("%s 舊集數 %s 無法取回，從訂閱檔移除：%s", show["title"], ep["file"], e)
    return kept


def make_episode(key: str, show: dict, pool, now, mode, call, synth) -> tuple[dict, str]:
    since = window(now, mode)
    stories, section_ids = build_candidates(pool, show, since)
    log.info("%s 候選新聞：%s", show["title"],
             {config.CTEE_CATEGORIES[k]: len(v) for k, v in section_ids.items()})
    if len(stories) < 15:
        raise RuntimeError(f"{show['title']} 只有 {len(stories)} 則候選新聞，新聞庫可能還沒累積夠")
    brief = summarize.summarize(show, stories, section_ids, now, mode, **({"call": call} if call else {}))
    d = SITE / show["path"] / "episodes" if show["path"] else SITE / "episodes"
    d.mkdir(parents=True, exist_ok=True)
    fname = f"{now:%Y-%m-%d}.mp3"
    out = d / fname
    engine = synth(brief.script, out, show["voice"], show["rate"])
    tag = "（含週末）" if mode == "monday" else ""
    ep = {
        "file": fname,
        "title": f"{now.month}/{now.day}（{summarize.WEEKDAYS[now.weekday()]}）{show['episode_label']}{tag}",
        "published": now.isoformat(),
        "bytes": out.stat().st_size,
        "duration": MP3(out).info.length,
        "description": show_notes(brief.script, stories, brief.items),
        "engine": engine,
        "stories": len(stories),
        "counts": {config.CTEE_CATEGORIES[k]: v for k, v in brief.counts.items()},
    }
    log.info("%s 完成：%.1f 分鐘，%d 則，語音 %s", show["title"], ep["duration"] / 60,
             sum(brief.counts.values()), engine)
    return ep, brief.script


def run(now: datetime, mode: str, site_url: str, *, only: list[str] | None = None, pool=None,
        call=None, synth=speech.synthesize, restore=restore_previous) -> dict:
    pool = ctee.collect() if pool is None else pool
    SITE.mkdir(parents=True, exist_ok=True)
    only = list(config.SHOWS) if only is None else only

    episodes = {}
    for key, show in config.SHOWS.items():   # 每次部署都要包含兩個節目的所有檔案
        shutil.copy(ROOT / "static" / show["cover"], SITE / show["cover"])
        episodes[key] = restore(load_state(show)[: config.KEEP_EPISODES], site_url, show)

    errors, done = [], {}
    for key in only:
        show = config.SHOWS[key]
        try:
            ep, script = make_episode(key, show, pool, now, mode, call, synth)
            episodes[key] = [ep] + [e for e in episodes[key] if e["file"] != ep["file"]][: config.KEEP_EPISODES - 1]
            done[key] = ep
            (SITE / f"script_{key}.txt").write_text(script, "utf-8")
        except Exception as e:  # noqa: BLE001  一個節目失敗，另一個照常發布
            log.exception("%s 產生失敗", show["title"])
            errors.append(f"{show['title']}：{e}")
            # 寫成 GitHub 註解，執行紀錄頁面（與公開 API）直接看得到失敗原因
            print(f"::error title={show['title']} 產生失敗::{str(e)[:400]}", flush=True)
            if "spending cap" in str(e):
                break   # 消費上限是整個專案共用，另一個節目也不用試了

    for key, show in config.SHOWS.items():
        d = SITE / show["path"] if show["path"] else SITE
        d.mkdir(parents=True, exist_ok=True)
        (d / "feed.xml").write_text(feed.build_feed(episodes[key], site_url, show), "utf-8")
        state_path(show).parent.mkdir(exist_ok=True)
        state_path(show).write_text(json.dumps(episodes[key], ensure_ascii=False, indent=1), "utf-8")
    (SITE / "index.html").write_text(
        feed.build_index([(s, episodes[k]) for k, s in config.SHOWS.items()], site_url), "utf-8")
    (SITE / ".nojekyll").write_text("")
    ctee.save(pool)

    ERRORS.write_text("\n".join(errors), "utf-8") if errors else ERRORS.unlink(missing_ok=True)
    if errors and not done:
        raise RuntimeError("所有節目都產生失敗：" + "；".join(errors))
    return done


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now = datetime.now(TW)
    mode = os.environ.get("MODE", "auto") or "auto"
    if "--plan" in sys.argv:
        shows = plan(now, mode)
        print(f"generate={'true' if shows else 'false'}")
        print(f"shows={','.join(shows)}")
        log.info("模式 %s，%s：%s", mode, now.strftime("%H:%M"), shows or "不需產生")
        return
    site_url = os.environ.get("SITE_URL", "").strip()
    if not site_url:
        sys.exit("缺少 SITE_URL（GitHub Pages 網址）")
    only = [s for s in os.environ.get("SHOWS", "").split(",") if s] or None
    content_mode = mode if mode in ("weekday", "monday") else ("monday" if now.weekday() == 0 else "weekday")
    log.info("模式：%s（內容 %s），節目：%s", mode, content_mode, only or "全部")
    run(now, content_mode, site_url, only=only)


if __name__ == "__main__":
    main()
