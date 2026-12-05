"""Sandy Podcast — 設定檔（要調整分類、則數、聲音都改這裡）"""

TIMEZONE = "Asia/Taipei"
KEEP_EPISODES = 30            # 每個節目只保留最近幾集（舊的 MP3 會自動刪掉）

# ── 新聞來源：工商時報「即時」各分類 RSS ─────────────────────────
# 每個分類的 RSS 只列最新 15 則，所以排程每 15 分鐘收集一次，累積成「新聞庫」（state/pool.json）
CTEE_CATEGORIES = {
    "policy": "要聞",
    "stock": "證券",
    "finance": "金融",
    "p-tax": "稅法",
    "industry": "產業",
    "tech": "科技",
    "house": "房市",
    "world": "國際",
}
CTEE_RSS = "https://www.ctee.com.tw/rss_web/livenews/{slug}"
# 工商時報當日新聞網站地圖（補足 RSS 漏掉的；抓不到會自動略過）
CTEE_SITEMAP = "https://www.ctee.com.tw/sitemaps/sitemap_newstoday.xml"
POOL_KEEP_DAYS = 4            # 新聞庫保留天數

# ── 每天早上產生節目的時段（台灣時間）─────────────────────────
# 外部排程每 15 分鐘觸發一次；在這個時段內、且今天還沒產生，才會產生節目（失敗會在下一次自動重試）
GENERATE_WINDOW = ("05:15", "09:00")

# ── 兩個節目 ─────────────────────────────────────────────
# sections：依朗讀順序排列的（分類, 至少幾則）
SHOWS = {
    "invest": {
        "title": "Sandy Podcast",
        "author": "Sandy",
        "description": "每天早上自動產生的工商時報即時新聞重點：要聞、產業、科技、證券（私人自用）。",
        "episode_label": "晨間財經簡報",
        "path": "",                       # 網址根目錄（沿用原本的訂閱網址 /feed.xml）
        "state": "episodes.json",
        "cover": "cover.png",
        "voice": "zh-TW-HsiaoChenNeural",  # 女聲
        "rate": "+8%",
        "sections": [("policy", 18), ("industry", 22), ("tech", 18), ("stock", 22)],
        "watch_title": "今日留意",
    },
    "estate": {
        "title": "Sandy 房產財經",
        "author": "Sandy",
        "description": "每天早上自動產生的工商時報即時新聞重點：國際、金融、稅法、房市（私人自用）。",
        "episode_label": "房產財經簡報",
        "path": "estate",                 # 訂閱網址 /estate/feed.xml
        "state": "episodes_estate.json",
        "cover": "cover_estate.png",
        "voice": "zh-TW-YunJheNeural",     # 男聲，和財經節目區隔
        "rate": "+8%",
        "sections": [("world", 14), ("finance", 12), ("p-tax", 8), ("house", 16)],
        "watch_title": "今日房市觀察重點",
    },
}

# ── AI 摘要 ─────────────────────────────────────────────
# 在 GitHub 的 Variables 設定 LLM_PROVIDER=gemini 或 claude（預設 gemini）
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-3.5-flash"]   # 第一個失敗會自動改用下一個
CLAUDE_MODEL = "claude-sonnet-5-5"
AI_TIME_BUDGET_MIN = 12       # 每個節目 AI 摘要階段的時間上限（分鐘），超過就停止追加，用標題快訊補足
