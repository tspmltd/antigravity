#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/notify_discord_csr695_696.py — Send CSR-695 & CSR-696 research summary to Discord."""
import json
import urllib.request
from datetime import datetime, timedelta, timezone

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
assert AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
WEBHOOK_URL = "https://discord.com/api/webhooks/1570612187016339536/IrcGwpQ_R2VoKK67bKHHngRXFxTIzwr_nifzNU_knydNKMFkQzfhhI7ZBcv4-w5G7DUy"

now_str = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")

embed = {
    "title": "📋 [Agy Platform] 自律研究レポート — CSR-695 & CSR-696 完了通知",
    "description": (
        "**APEX Phase8（MakerOffset × Trail/TP15）自律探索サイクル結果**\n"
        "憲法第4条・第5条に基づく2サイクル（計6イテレーション）の検証が完了しました。\n"
        "安全ガバナンス規律（`WIRE=NO`, `LIVE=OFF`, `AUTO_APPLY=OFF`）に従い、全件台帳記録および正本反映済みです。"
    ),
    "color": 15158332,  # Red/Amber (FAIL & Protective Hold)
    "fields": [
        {
            "name": "📌 CSR-695: 適応型Makerオフセット探索 (3 Iterations)",
            "value": (
                "• `P8_ADAPTIVE_H1_LINEAR` (線形深度適応): **FAIL** | OOS N=64 | PF=0.4661 | Net=-143.83bp (hash: `0267c3ea`)\n"
                "• `P8_ADAPTIVE_H2_SIGMOID` (シグモイド適応): **FAIL** | OOS N=64 | PF=0.4573 | Net=-153.44bp (hash: `546f9113`)\n"
                "• `P8_ADAPTIVE_H3_COMPOSITE` (複合適応): **FAIL** | OOS N=64 | PF=0.4577 | Net=-153.26bp (hash: `754d4e6f`)\n"
                "👉 **結論**: スプレッド内部への侵入は約定単価を悪化させ、SL被弾が急増（逆選択被弾）。"
            ),
            "inline": False,
        },
        {
            "name": "📌 CSR-696: キャンセル急増連動ディフェンシブ退避・VETO (3 Iterations)",
            "value": (
                "• `P8_DEF_H1_PULLBACK_MILD` (0.985退避): **FAIL** | OOS N=64 | PF=0.4669 | Net=-143.52bp (hash: `f64f097b`)\n"
                "• `P8_DEF_H2_PULLBACK_DEEP` (0.995退避): **FAIL** | OOS N=63 | PF=0.4621 | Net=-144.82bp (hash: `93f4ec8e`)\n"
                "• `P8_DEF_H3_VETO_POST` (POST一括拒否): **FAIL** | OOS N=63 | PF=0.4621 | Net=-144.82bp (hash: `cde9040c`)\n"
                "👉 **結論**: 単純なキャンセル量閾値ではSL被弾を削り切れず。補充速度やキュー消化率との複合化が必要。"
            ),
            "inline": False,
        },
        {
            "name": "🛡️ 運用ガバナンス判定（Protection Lock）",
            "value": (
                "• **本番・シャドウ反映**: 全件FAILにつき自動昇格は**物理遮断**。\n"
                "• **現行ベースライン**: **`P8_PASS`（固定 0.97, Net +136.22bp, PF 1.3113）を完全維持**。\n"
                "• **正本記録**: `FIX.me` および `MEM.me`（MEM.md）へ CSR-695 / CSR-696 として追記完了。"
            ),
            "inline": False,
        },
    ],
    "footer": {"text": f"Agy Research Sentinel | {now_str}"},
}

payload = {"embeds": [embed]}

req = urllib.request.Request(
    WEBHOOK_URL,
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json", "User-Agent": "AgyPlatform-ResearchSentinel"},
)

try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        print(f"[discord] successfully sent notification, status={resp.status}")
except Exception as e:
    print(f"[discord] failed to send notification: {e}")
    raise SystemExit(1)
