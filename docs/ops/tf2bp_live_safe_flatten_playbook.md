# TF2BP LIVE SAFE_FLATTEN 手順書（Phase 2）

**STATUS:** LOCK（2026-10-21 · CSR-609）  
**自動実装:** しない。Watchdog / runner は flatten しない。  
**成功条件:** `get_positions` が空 **かつ** ACTIVE 子注文 0。ローカル FLAT は成功に数えない。

対象: `FX_BTC_JPY` · size 上限 0.001（超過は手順を止めて人判断）。

---

## いつ使う

- `SAFE_HALT` で建玉が残っている
- runner 死亡で取引所に残玉がある
- オペレータが明示的に Flat すると決めたとき

使わない: Watchdog STALL、429、ログが静か、戦略 EXIT。

---

## 手順

1. runner を止める（`scripts/stop-tf2bp-micro-live.sh`）。成功 = process 0。venue flat は見ない。  
2. 読み取りだけ: `get_positions` と `get_child_orders(ACTIVE)`。net と ACTIVE 件数を記録する。  
3. ACTIVE があれば cancel。再読して ACTIVE=0 を確認。  
4. `abs(net) > ε` なら、反対成行で **その net だけ** 閉じる。size > 0.001 ならここで止める。  
5. 2秒待ち、`get_positions` と ACTIVE を再読する。  
6. 成功: positions 空 **かつ** ACTIVE 0。失敗: 残玉あり → 再読、成行を重ねない。  
7. runner は止めたまま。再起動は BOOT→RECONCILE が先。補償 BUY 禁止。

---

## 禁止

- Watchdog からの自動 flatten  
- SIGTERM ハンドラでの成行  
- 「止めた＝FLAT」  
- 残玉確認前の NEW 起動
