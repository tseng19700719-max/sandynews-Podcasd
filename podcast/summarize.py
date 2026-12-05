"""把新聞交給 AI，產生可直接朗讀的播報稿。支援 Gemini（預設）與 Claude。

做法：依節目設定的分類順序，每個分類各自請 AI 從該分類的新聞挑選、統整並撰寫，輸出 JSON。
程式會實際計算每段則數，不足就自動再請 AI 補；補了還不夠就用標題補成快訊。
內容重複或高度相關的新聞，請 AI 統整成一則（一則可對應多個新聞編號）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

import config
from podcast.fetch import Story

log = logging.getLogger(__name__)
WEEKDAYS = "一二三四五六日"

# ── 各分類的挑選重點 ─────────────────────────────────────────────
SECTION_GUIDE = {
    "policy": ("政經焦點、總經趨勢與經濟數據、政府政策、稅務法務、重大綜合要聞。",
               "涵蓋不同議題，同一事件只講一則；講經濟數據時說清楚公布值與代表意義（清單有提供才講）。"),
    "industry": ("半導體、AI 伺服器、電子零組件、傳產、鋼鐵塑化、生技醫療、能源綠能、機械、紡織、食品等各產業動態與趨勢。",
                 "同一家公司最多一則、同一產業最多三則，盡量涵蓋不同產業；點出產業趨勢與對相關台廠的影響。"),
    "tech": ("AI、半導體製程與先進封裝、伺服器、PC 與手機、網通、記憶體、國際科技大廠動態與科技供應鏈。",
             "同一家公司最多一則；點出供應鏈趨勢與可能受惠或受影響的台廠。"),
    "stock": ("台股大盤與法人資金動向、類股輪動、個股營收與法說、ETF、期貨與權證、興櫃與新股。",
              "大盤與法人一到兩則即可，其餘涵蓋不同類股與不同公司，同一家公司最多一則；重點放在產業趨勢的廣度，不要集中在少數熱門股。"),
    "world": ("全球政經、國際金融市場、各國央行與經濟數據、地緣政治、國際企業與產業動態。",
              "涵蓋美國、中國、日韓與亞太、歐洲、中東等不同地區；若可能影響台灣經濟、利率、匯率或房市，用一句話點出。"),
    "finance": ("央行與利率、房貸與信用管制、銀行與保險動態、外匯與新台幣、金融監理新制。",
                "房貸利率、房貸成數、信用管制、銀行放款相關新聞優先；同一家金融機構最多一則。"),
    "p-tax": ("房地合一稅、房屋稅、地價稅、贈與稅與遺產稅、綜所稅及各項稅務新制與國稅局案例。",
              "與不動產相關的稅務優先；講清楚適用對象與金額門檻（清單有寫才講）。"),
    "house": ("房市政策、交易量價、預售屋與新案、各縣市區域行情、建商動態、租屋與居住安全、房貸。",
              "涵蓋不同縣市與不同議題；同一建案或同一建商最多一則。"),
}

WRITING_RULES = """【寫作規則——這是要「唸出來」的稿子】
1. 台灣慣用的繁體中文，口語、精簡，像專業財經新聞主播。純文字，不要 Markdown、條列符號、表情符號或網址。
2. 提到台股個股寫成「公司名(代號)」，例如「台積電(2330)」，代號要清單有寫才加。
3. 漲跌用文字講方向，例如「上漲2.5%」，不要寫正負號。
4. 只能使用清單中出現的事實與數字，嚴禁自行補充或推測。不確定就不講。
5. 人事、法律、調查、傳聞類消息，必須照新聞原本的說法（「據報導」「傳出」），不可講得更確定或更嚴重。
6. 不給任何買賣建議。
7. 每則獨立成段：前三則重點各二到三句；其餘各一到兩句（約 40 到 80 字），節奏明快。"""


@dataclass
class Item:
    section: str
    ids: list[int]
    text: str


@dataclass
class Briefing:
    script: str
    items: list[Item] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)


def _candidates(stories: list[Story], ids: list[int], now: datetime, exclude: set[int]) -> str:
    lines = []
    for n in ids:
        if n in exclude:
            continue
        s = stories[n - 1]
        t = s.published.astimezone(now.tzinfo).strftime("%m/%d %H:%M")
        merged = f"（{len(s.items)}篇相關）" if len(s.items) > 1 else ""
        line = f"{n}|{t}|{s.title}{merged}"
        if s.summary:
            line += f"｜{s.summary[:130]}"
        lines.append(line)
    return "\n".join(lines)


def build_section_prompt(show: dict, slug: str, need: int, stories: list[Story], ids: list[int],
                         now: datetime, mode: str, exclude: set[int],
                         chosen: list[str] | None = None) -> str:
    name = config.CTEE_CATEGORIES[slug]
    focus, breadth = SECTION_GUIDE[slug]
    window = "上週五早上到現在（含週末）" if mode == "monday" else "過去二十四小時"
    already = ""
    if chosen:
        already = "\n【本段已選的新聞（不可重複）】\n" + "\n".join(f"- {c[:40]}" for c in chosen) + "\n"
    return f"""你是專業的台灣財經新聞主播，正在製作「{show['title']}」語音晨間簡報中的「{name}」段落。
以下是工商時報即時新聞「{name}」分類{window}的新聞（格式：編號|時間|標題｜摘要）。

【本段重點】{focus}
【挑選與統整】
- 請挑出「至少 {need} 則」不同的新聞，依重要性排列。
- 內容相同或高度相關的多篇新聞（同一事件、同一公司的同一議題），要統整成一則，ids 列出所有相關編號。
- 廣度要求：{breadth}
- 清單中若真的不足 {need} 則，有幾則挑幾則，絕不可編造或重複。
{already}
{WRITING_RULES}

【輸出格式】只輸出 JSON，不要任何其他文字：
{{"items": [{{"ids": [新聞編號，可多個], "text": "這則新聞的播報稿"}}]}}

【新聞清單】
{_candidates(stories, ids, now, exclude)}"""


def _parse_items(raw: str, slug: str, allowed: set[int], used: set[int]) -> list[Item]:
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < 0:
        raise ValueError(f"AI 回傳不是 JSON：{raw[:200]}")
    data = json.loads(raw[start:end + 1])
    items = []
    for d in data.get("items", []):
        ids = [int(i) for i in d.get("ids", []) if str(i).isdigit() and int(i) in allowed]
        text = str(d.get("text", "")).strip()
        new_ids = [i for i in ids if i not in used]
        if not text or not new_ids:
            continue   # 空白、沒有對應新聞編號（可能是編造）或整則重複
        used.update(new_ids)
        items.append(Item(slug, new_ids, text))
    return items


# ── AI 呼叫 ─────────────────────────────────────────────
def _gemini(prompt: str) -> str:
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    last = None
    for model in config.GEMINI_MODELS:
        kw = dict(max_output_tokens=16000, response_mime_type="application/json")
        if model.startswith("gemini-2.5"):
            kw["thinking_config"] = types.ThinkingConfig(thinking_budget=0)   # 不需要深度思考，關掉以加速
        for attempt in range(1, 4):
            try:
                t0 = time.time()
                r = client.models.generate_content(model=model, contents=prompt,
                                                   config=types.GenerateContentConfig(**kw))
                if r.text and r.text.strip():
                    log.info("Gemini %s 回應 %.0f 秒", model, time.time() - t0)
                    return r.text.strip()
            except Exception as e:  # noqa: BLE001
                last = e
                msg = str(e)
                if "spending cap" in msg or "spend cap" in msg:
                    # 專案的消費上限已達：換模型也沒用，立刻停止，不要空等
                    raise RuntimeError("Gemini 全部失敗：已達 Google AI Studio 設定的消費上限（spending cap），"
                                       "請到 https://ai.studio/spend 調高上限") from e
                if "per day" in msg or "PerDay" in msg:
                    log.error("Gemini %s 今日額度已用完，改用下一個模型", model)
                    break
                limited = "429" in msg or "RESOURCE_EXHAUSTED" in msg
                wait = 40 if limited else 8 * attempt
                log.warning("Gemini %s 失敗（第 %d 次，%d 秒後重試）：%s", model, attempt, wait, msg[:200])
                time.sleep(wait)
    raise RuntimeError(f"Gemini 全部失敗：{last}")


def _claude(prompt: str) -> str:
    import anthropic
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=4)
    r = client.messages.create(model=config.CLAUDE_MODEL, max_tokens=16000,
                               messages=[{"role": "user", "content": prompt}])
    return "".join(b.text for b in r.content if b.type == "text").strip()


def default_call(prompt: str) -> str:
    provider = os.environ.get("LLM_PROVIDER", "gemini").lower()
    order = [_claude, _gemini] if provider == "claude" else [_gemini, _claude]
    keys = {_claude: "ANTHROPIC_API_KEY", _gemini: "GEMINI_API_KEY"}
    err = None
    for fn in order:
        if not os.environ.get(keys[fn]):
            continue
        try:
            return fn(prompt)
        except Exception as e:  # noqa: BLE001  主要供應商失敗就換另一家（若有設定金鑰）
            err = e
            log.error("%s 失敗：%s", fn.__name__, e)
    raise RuntimeError(f"AI 摘要失敗（請確認 API 金鑰）：{err}")


def _watch_points(items: list[Item], call: Callable[[str], str]) -> list[str]:
    prompt = """以下是今天晨間簡報已播報的新聞。請根據這些內容，提出一到三個今天值得留意的觀察重點
（例如將公布的數據、會議、政策、事件後續），每點一句話。只能根據下列內容，不可編造日期或數字。
只輸出 JSON：{"watch": ["第一點", "第二點"]}

""" + "\n".join(f"- {i.text}" for i in items[:60])
    try:
        raw = call(prompt)
        raw = raw[raw.find("{"): raw.rfind("}") + 1]
        return [str(w).strip() for w in json.loads(raw).get("watch", []) if str(w).strip()][:3]
    except Exception as e:  # noqa: BLE001  觀察重點失敗不影響整集
        log.warning("觀察重點產生失敗：%s", e)
        return []


def _intro(pos: int, total: int, name: str) -> str:
    if pos == 0:
        return f"首先是{name}。"
    if pos == total - 1:
        return f"最後是{name}。"
    return f"接下來是{name}。"


# ── 主流程 ─────────────────────────────────────────────
def summarize(show: dict, stories: list[Story], section_ids: dict[str, list[int]],
              now: datetime, mode: str, call: Callable[[str], str] = default_call,
              pause: float = 2.0) -> Briefing:
    deadline = time.time() + config.AI_TIME_BUDGET_MIN * 60
    used: set[int] = set()
    by_sec: dict[str, list[Item]] = {}
    for slug, minimum in show["sections"]:
        ids = section_ids.get(slug, [])
        need = min(minimum, len(ids))
        got: list[Item] = []
        name = config.CTEE_CATEGORIES[slug]
        for round_ in range(3):   # 第一次 + 最多補兩次
            missing = need - len(got)
            if missing <= 0 or all(i in used for i in ids):
                break
            if round_ > 0 and time.time() > deadline:
                log.warning("AI 摘要已超過 %d 分鐘，停止追加", config.AI_TIME_BUDGET_MIN)
                break
            prompt = build_section_prompt(show, slug, need if round_ == 0 else missing, stories, ids,
                                          now, mode, used, [i.text for i in got] if got else None)
            time.sleep(pause)
            try:
                new = _parse_items(call(prompt), slug, set(ids), used)
            except Exception as e:  # noqa: BLE001
                log.warning("%s 第 %d 次失敗：%s", name, round_ + 1, str(e)[:200])
                if "全部失敗" in str(e) or "AI 摘要失敗" in str(e):
                    raise
                continue
            got.extend(new)
            log.info("%s：第 %d 次取得 %d 則，累計 %d／%d（候選 %d 則）",
                     name, round_ + 1, len(new), len(got), need, len(ids))
            if not new:
                break
        # 保底：仍不足就用同分類的標題補成一句快訊
        for n in ids:
            if len(got) >= need:
                break
            if n not in used:
                used.add(n)
                got.append(Item(slug, [n], f"另外，{stories[n - 1].title}。"))
        by_sec[slug] = got

    ai_count = sum(1 for v in by_sec.values() for i in v if not i.text.startswith("另外，"))
    if ai_count < 10:
        raise RuntimeError(f"AI 只寫出 {ai_count} 則（可能是額度用完或新聞庫太少），不發布")
    counts = {k: len(v) for k, v in by_sec.items()}
    total = sum(counts.values())

    date = f"{now.month}月{now.day}日星期{WEEKDAYS[now.weekday()]}"
    extra = "週一版，包含週末的新聞" if mode == "monday" else ""
    parts = [f"早安，今天是{date}，這是{show['title']}{extra}。今天為您整理 {total} 則工商時報即時新聞重點。"]
    ordered: list[Item] = []
    secs = [s for s, _ in show["sections"] if by_sec.get(s)]
    for pos, slug in enumerate(secs):
        parts.append(_intro(pos, len(secs), config.CTEE_CATEGORIES[slug]))
        parts.extend(i.text for i in by_sec[slug])
        ordered.extend(by_sec[slug])
    watch = _watch_points(ordered, call) if time.time() < deadline + 300 else []
    if watch:
        parts.append(f"{show['watch_title']}：" + "".join(
            f"第{'一二三'[k]}，{w}" for k, w in enumerate(watch)))
    parts.append("以上是今天的晨間簡報，祝您順利。")
    log.info("%s 各段則數：%s，共 %d 則", show["title"],
             {config.CTEE_CATEGORIES[k]: c for k, c in counts.items()}, total)
    return Briefing("\n\n".join(parts), ordered, counts)
