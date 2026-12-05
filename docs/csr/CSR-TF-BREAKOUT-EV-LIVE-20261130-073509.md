# CSR: TF_BREAKOUT_FLOW_EV_900 LIVE start

- ts_jst: 2026-11-30T07:35:09.499926+09:00
- strategy: TF_BREAKOUT_FLOW_EV_900
- size: 0.001 BTC
- product: FX_BTC_JPY
- wire: YES
- live: ON
- auto_apply_live: false
- never_MARKET: true
- go_flag: /home/azureuser/antigravity/data/GO_TF_EV_LIVE.flag
- trigger: user_explicit_GO
- runner: scripts/live/run_tf_breakout_ev_live.py
