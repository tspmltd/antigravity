# FIX_PRUNE Post-Mortem — `CH_20261116150537_WOBIMM4X2_LOW_BOOK_REPLENISH_L`

- **pruned_jst**: `2026-11-17T09:06:02.524851+09:00`
- **status**: `PRUNED`
- **governance**: LIVE=OFF WIRE=NO ENFORCE=0 AUTO_APPLY_LIVE=False

## Final Scorecard
- Trades=125
- WinRate=44.0%
- Net_bp=-26.7771
- PF=0.921
- AvgHold_s=35.3418

## Payoff Structure
- avg_win_bp=5.6722
- avg_loss_bp=-4.8393
- payoff_ratio=1.1721
- breakeven_wr_pct=46.0379
- wr_gap_pp=-2.0379
- tags=[]

## Toxicity / Regime (Loss vs Win)
- feature_join=INSUFFICIENT_DATA
- comparisons={"hold_sec": {"win_mean": 44.6722, "loss_mean": 28.0107, "delta_loss_minus_win": -16.6615}, "ofi": {"status": "INSUFFICIENT_DATA"}}
- tags=[]

## PROT Inverse Effect
- {"applicable": false}

## Failed Signature (factory block)
- failed_signature=`CH|GENERIC_UNDERWATER`
- failure_tags=['GENERIC_UNDERWATER']

## Lesson (fact)
- Strategy `CH_20261116150537_WOBIMM4X2_LOW_BOOK_REPLENISH_L` met prune gate (Trades>=100 & Net<-20.0bp or WR<42.0% & Net<0).
- Primary tags: GENERIC_UNDERWATER

## Recurrence Prevention
- Do not regenerate challengers matching `failed_signature=CH|GENERIC_UNDERWATER`.
- Recorded in `data/audit/failed_structure_signatures.jsonl` (append-only).
