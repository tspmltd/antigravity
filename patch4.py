import re

path = "antigravity/quant_pipeline/run_dryrun_umm_tf2bp_24h.py"
with open(path, "r") as f:
    content = f.read()

# 1. imports
content = content.replace(
    "from ..strategies.tf2bp_peg_v3_strategy import TF2BP_PEG_v3_Strategy",
    "from ..strategies.tf2bp_peg_v3_strategy import TF2BP_PEG_v3_Strategy\nfrom ..strategies.tf2b_10_10_strategy import TF2B_10_10_Strategy"
)

# 2. instantiate
content = content.replace(
    "self.tf2bp_v3 = TF2BP_PEG_v3_Strategy(self.config_data.get(\"tf2bp_peg_v3_config\") or {})",
    "self.tf2bp_v3 = TF2BP_PEG_v3_Strategy(self.config_data.get(\"tf2bp_peg_v3_config\") or {})\n        self.tf2b_10_10 = TF2B_10_10_Strategy(self.config_data.get(\"tf2bp_config\", {}))"
)

# 3. account
content = content.replace(
    "self.tf2bp_v3_account = {\"trades\": 0, \"wins\": 0, \"losses\": 0, \"pnl\": 0.0}",
    "self.tf2bp_v3_account = {\"trades\": 0, \"wins\": 0, \"losses\": 0, \"pnl\": 0.0}\n        self.tf2b_10_10_account = {\"trades\": 0, \"wins\": 0, \"losses\": 0, \"pnl\": 0.0}"
)

# 4. tick block
eval_block = """                    # 4. TF2BP_PEG_v3 戦略評価 (OBSERVATION: AgingGuard+BE3+FakeLiq · CSR-522)
                    tf2bp_v3_res = self.tf2bp_v3.on_tick(
                        mid_price=snap.mid_price,
                        best_bid=snap.best_bid,
                        best_ask=snap.best_ask,
                        taker_vol_bid=snap.taker_volume_bid,
                        taker_vol_ask=snap.taker_volume_ask,
                        ask_depth_1=snap.ask_depth_1,
                        bid_depth_1=snap.bid_depth_1,
                        taker_aggressiveness=snap.taker_aggressiveness,
                        cancel_rate=snap.cancel_rate,
                        refill_rate=snap.refill_rate,
                        adverse_score=adv_score,
                        avoidance_on=adv_on,
                        last_sell_price=float(getattr(snap, "last_sell_price", 0.0) or 0.0),
                        last_buy_price=float(getattr(snap, "last_buy_price", 0.0) or 0.0),
                        imbalance=float(getattr(snap, "imbalance", 0.0) or 0.0),
                    )
                    self._process_strategy_action("TF2BP_PEG_v3", self.tf2bp_v3, tf2bp_v3_res, snap)

                    # 4.5 TF2B_10.10 戦略評価
                    tf2b_10_10_res = self.tf2b_10_10.on_tick(
                        mid_price=snap.mid_price,
                        best_bid=snap.best_bid,
                        best_ask=snap.best_ask,
                        taker_vol_bid=snap.taker_volume_bid,
                        taker_vol_ask=snap.taker_volume_ask,
                        adverse_score=adv_score,
                        cancel_recommendation=False,
                        avoidance_on=adv_on,
                        bid_depth_1=snap.bid_depth_1,
                        ask_depth_1=snap.ask_depth_1,
                        imbalance=float(getattr(snap, "imbalance", 0.0) or 0.0),
                    )
                    self._process_strategy_action("TF2B_10_10", self.tf2b_10_10, tf2b_10_10_res, snap)
"""
content = re.sub(r'(\s*# 4\. TF2BP_PEG_v3.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n.*?\n)', eval_block, content, count=1, flags=re.DOTALL)

# 5. pos string
content = content.replace(
    "tf_v2_pos_str = _pos_str(self.tf2bp_v3, self.tf2bp_v3.total_pnl_bp)",
    "tf_v2_pos_str = _pos_str(self.tf2bp_v3, self.tf2bp_v3.total_pnl_bp)\n                    tf2b_10_10_pos_str = _pos_str(self.tf2b_10_10, self.tf2b_10_10.total_pnl_bp)"
)
content = content.replace("tf_v2_pos_str,", "tf_v2_pos_str, tf2b_10_10_pos_str,")

# 6. account selector
content = content.replace(
    "elif name == \"TF2BP_PEG_v3\":\n            acc = self.tf2bp_v3_account",
    "elif name == \"TF2BP_PEG_v3\":\n            acc = self.tf2bp_v3_account\n        elif name == \"TF2B_10_10\":\n            acc = self.tf2b_10_10_account"
)

# 7. window stats
content = content.replace(
    "            tf_v2_24h = self.tf2bp_v3.get_window_stats(24.0)\n        except",
    "            tf_v2_24h = self.tf2bp_v3.get_window_stats(24.0)\n            tf10_10_24h = self.tf2b_10_10.get_window_stats(24.0)\n        except"
)
content = content.replace(
    "        v2_24h = self.tf2bp_v3.get_window_stats(24.0)\n\n",
    "        v2_24h = self.tf2bp_v3.get_window_stats(24.0)\n        tf10_10_24h = self.tf2b_10_10.get_window_stats(24.0)\n\n"
)

# 8. state dump
content = content.replace(
    "\"tf2bp_peg_v3\": {",
    "\"tf2b_10_10\": {\n                    \"position\": self.tf2b_10_10.position_side or \"FLAT\",\n                    \"total_trades\": self.tf2b_10_10.total_trades,\n                    \"win_trades\": self.tf2b_10_10.win_trades,\n                    \"total_pnl\": round(self.tf2b_10_10.total_pnl, 1),\n                    \"total_pnl_bp\": round(self.tf2b_10_10.total_pnl_bp, 2),\n                },\n                \"tf2bp_peg_v3\": {"
)

# 9. Discord rep
content = content.replace(
    "                    \"inline\": False,\n                },\n                {\n                    \"name\": \"🔬 ③ TF2BP_PEG_v3 (OBSERVATION · CSR-522)\",",
    "                    \"inline\": False,\n                },\n                {\n                    \"name\": \"🔥 ④ TF 2B_10.10 (High Imb + Low Ask Depth)\",\n                    \"value\": f\"• 建玉: `{self.tf2b_10_10.position_side or 'FLAT'}`\\n• 24h PnL: `{self.tf2b_10_10.total_pnl_bp:+.2f} bp` ({tf10_10_24h['win_trades']}勝 {tf10_10_24h['loss_trades']}敗)\\n• 新規発見(TF2B11.3)のエントリーロジック\",\n                    \"inline\": False,\n                },\n                {\n                    \"name\": \"🔬 ③ TF2BP_PEG_v3 (OBSERVATION · CSR-522)\",",
)
content = content.replace(
    "                    \"inline\": False,\n                },\n                {\n                    \"name\": \"🔬 ③ TF2BP_PEG_v3 (AgingGuard+BE3+FakeLiq · CSR-522)\",",
    "                    \"inline\": False,\n                },\n                {\n                    \"name\": \"🔥 ④ TF 2B_10.10 (High Imb + Low Ask Depth)\",\n                    \"value\": f\"• 建玉: `{self.tf2b_10_10.position_side or 'FLAT'}`\\n• 24h PnL: `{self.tf2b_10_10.total_pnl_bp:+.2f} bp` ({tf10_10_24h['win_trades']}勝 {tf10_10_24h['loss_trades']}敗)\\n• 新規発見(TF2B11.3)のエントリーロジック\",\n                    \"inline\": False,\n                },\n                {\n                    \"name\": \"🔬 ③ TF2BP_PEG_v3 (AgingGuard+BE3+FakeLiq · CSR-522)\",",
)

with open(path, "w") as f:
    f.write(content)
print("patch applied")
