"""
news_pipeline/x_growth_posts.py: フォロワー獲得用コンテンツ (固定ポスト自己紹介 + 人気銘柄ウォッチ)
========================================================================================
- 固定ポスト向けアカウント自己紹介 (週1回まで自動再投稿可 / 初回は即時)
- 東証人気大型株ウォッチリスト (寄り付き直後・昼休み) の値動き速報
- 内部用語禁止・3秒で内容が分かる文面
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from news_pipeline.x_notifier import XNotifier

logger = logging.getLogger("news_pipeline.x_growth_posts")

JST = timezone(timedelta(hours=9))
STATE_PATH = os.path.join(BASE_DIR, "data", "x_growth_post_state.json")

# フォロワー獲得向け人気大型株 (流動性・話題性)
DEFAULT_WATCHLIST: List[Tuple[str, str, str]] = [
    ("7203.T", "7203", "トヨタ"),
    ("9984.T", "9984", "ソフトバンクＧ"),
    ("6758.T", "6758", "ソニーＧ"),
    ("6857.T", "6857", "アドバンテスト"),
    ("8035.T", "8035", "東京エレクトロン"),
    ("8306.T", "8306", "三菱ＵＦＪ"),
]


class XGrowthPoster:
    """固定ポスト自己紹介 & 人気銘柄ウォッチの自動投稿"""

    def __init__(self, x_notifier: Optional[XNotifier] = None):
        self.x_notifier = x_notifier or XNotifier()
        self.state = self._load_state()

    def _load_state(self) -> Dict[str, Any]:
        today = datetime.now(JST).strftime("%Y-%m-%d")
        default = {
            "intro_last_posted": None,
            "intro_tweet_id": None,
            "watchlist_dates": {},
            "updated_at": today,
        }
        if not os.path.exists(STATE_PATH):
            return default
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return default
            data.setdefault("watchlist_dates", {})
            return data
        except Exception as e:
            logger.warning(f"[XGrowth] state読込失敗: {e}")
            return default

    def _save_state(self) -> None:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        self.state["updated_at"] = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"[XGrowth] state保存失敗: {e}")

    # ------------------------------------------------------------------
    # 1. 固定ポスト用 自己紹介
    # ------------------------------------------------------------------
    def build_intro_text(self) -> str:
        return "\n".join(
            [
                "🇯🇵日本株・世界市況の「速報×AI判定」アカウントです",
                "",
                "ここで届くもの",
                "・東証適時開示の重要材料（上方修正／自社株買い／TOB）",
                "・日経・米国株・為替の急変チャート",
                "・AIが注目と判定した銘柄メモ",
                "",
                "ノイズ開示は出しません。材料だけを厳選。",
                "フォローで寄り付き前の情報格差を減らしましょう。",
                "",
                "#日本株 #株クラ #適時開示 #米国株 #投資初心者",
            ]
        ).strip()

    def post_intro(self, force: bool = False, min_days: int = 7) -> Optional[str]:
        """
        自己紹介を投稿。既定は7日に1回まで (固定ポスト候補の鮮度維持)。
        force=True で即時投稿。
        """
        if not self.x_notifier.is_configured():
            logger.info("[XGrowth] X未設定のため自己紹介スキップ")
            return None

        last = self.state.get("intro_last_posted")
        if last and not force:
            try:
                last_dt = datetime.strptime(last, "%Y-%m-%d").replace(tzinfo=JST)
                if (datetime.now(JST) - last_dt).days < min_days:
                    logger.info(f"[XGrowth] 自己紹介は直近投稿済み ({last}) → スキップ")
                    return None
            except Exception:
                pass

        text = self.build_intro_text()
        tweet_id = self.x_notifier.post_tweet(text)
        if tweet_id:
            self.state["intro_last_posted"] = datetime.now(JST).strftime("%Y-%m-%d")
            self.state["intro_tweet_id"] = tweet_id
            self._save_state()
            logger.info(
                f"[XGrowth] 📌 自己紹介投稿成功: {tweet_id} "
                f"(固定推奨: https://x.com/i/status/{tweet_id})"
            )
        return tweet_id

    # ------------------------------------------------------------------
    # 2. 人気銘柄ウォッチリスト
    # ------------------------------------------------------------------
    def _fetch_watchlist_moves(self) -> List[Dict[str, Any]]:
        try:
            import yfinance as yf
        except Exception as e:
            logger.warning(f"[XGrowth] yfinance未利用: {e}")
            return []

        rows: List[Dict[str, Any]] = []
        tickers = [t[0] for t in DEFAULT_WATCHLIST]
        name_map = {t[0]: (t[1], t[2]) for t in DEFAULT_WATCHLIST}
        try:
            df = yf.download(tickers, period="5d", interval="1d", progress=False, threads=True)
            close = df["Close"] if "Close" in df else df
            for sym in tickers:
                code, name = name_map[sym]
                try:
                    s = close[sym].dropna() if hasattr(close, "columns") else close.dropna()
                    if len(s) < 2:
                        continue
                    last = float(s.iloc[-1])
                    prev = float(s.iloc[-2])
                    pct = ((last - prev) / prev) * 100.0 if prev else 0.0
                    rows.append(
                        {
                            "symbol": code,
                            "name": name,
                            "last": last,
                            "pct": pct,
                        }
                    )
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"[XGrowth] ウォッチリスト価格取得失敗: {e}")
        rows.sort(key=lambda r: abs(r["pct"]), reverse=True)
        return rows

    def build_watchlist_text(self, slot: str = "open") -> Optional[str]:
        rows = self._fetch_watchlist_moves()
        if not rows:
            return None

        now = datetime.now(JST)
        if slot == "open":
            header = f"👀【寄り付きウォッチ】人気6銘柄（{now.strftime('%m/%d %H:%M')}）"
            footer_note = "前場の値動きチェック用。材料が出たら速報します。"
        elif slot == "lunch":
            header = f"👀【昼休みウォッチ】人気6銘柄（{now.strftime('%m/%d %H:%M')}）"
            footer_note = "後場に向けた注目銘柄メモ。"
        else:
            header = f"👀【注目銘柄ウォッチ】（{now.strftime('%m/%d %H:%M')}）"
            footer_note = "材料が出たら速報します。"

        lines = [header, ""]
        for r in rows[:6]:
            sign = "+" if r["pct"] >= 0 else ""
            arrow = "▲" if r["pct"] >= 0 else "▼"
            lines.append(f"{arrow}{r['name']}（{r['symbol']}）{sign}{r['pct']:.2f}%")
        lines.append("")
        lines.append(footer_note)
        lines.append("#日本株 #株クラ #デイトレ #注目銘柄")
        return "\n".join(lines).strip()

    def post_watchlist(self, slot: str = "open", force: bool = False) -> Optional[str]:
        """slot=open|lunch を1日1回ずつ投稿"""
        if not self.x_notifier.is_configured():
            logger.info("[XGrowth] X未設定のためウォッチリストスキップ")
            return None

        today = datetime.now(JST).strftime("%Y-%m-%d")
        posted = self.state.setdefault("watchlist_dates", {})
        if not force and posted.get(slot) == today:
            logger.info(f"[XGrowth] ウォッチリスト {slot} は本日投稿済み → スキップ")
            return None

        text = self.build_watchlist_text(slot=slot)
        if not text:
            logger.warning("[XGrowth] ウォッチリスト本文生成失敗")
            return None

        tweet_id = self.x_notifier.post_tweet(text)
        if tweet_id:
            posted[slot] = today
            self.state["watchlist_dates"] = posted
            self._save_state()
            logger.info(f"[XGrowth] 👀 ウォッチリスト({slot})投稿成功: {tweet_id}")
        return tweet_id


def post_intro_now(force: bool = True) -> Optional[str]:
    return XGrowthPoster().post_intro(force=force)


def post_watchlist_now(slot: str = "open", force: bool = True) -> Optional[str]:
    return XGrowthPoster().post_watchlist(slot=slot, force=force)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    p = argparse.ArgumentParser(description="X growth posts")
    p.add_argument("--intro", action="store_true", help="自己紹介を投稿")
    p.add_argument("--watchlist", choices=["open", "lunch", "now"], help="ウォッチリスト投稿")
    p.add_argument("--dry-run", action="store_true", help="投稿せず本文表示")
    p.add_argument("--force", action="store_true", help="頻度制限を無視")
    args = p.parse_args()

    poster = XGrowthPoster()
    if args.intro:
        text = poster.build_intro_text()
        print("=== INTRO ===")
        print(text)
        if not args.dry_run:
            tid = poster.post_intro(force=args.force or True)
            print("tweet_id=", tid)
    if args.watchlist:
        slot = "open" if args.watchlist == "now" else args.watchlist
        text = poster.build_watchlist_text(slot=slot)
        print("=== WATCHLIST ===")
        print(text)
        if not args.dry_run:
            tid = poster.post_watchlist(slot=slot, force=args.force or True)
            print("tweet_id=", tid)
