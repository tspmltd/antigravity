# FIX_PRUNE Post-Mortem — `CH_20261116150537_WOBIMM4X2_HIGH_QUEUE_DEPLETION`

- **pruned_jst**: `2026-11-17T09:06:02.524851+09:00`
- **status**: `PRUNED`
- **governance**: LIVE=OFF WIRE=NO ENFORCE=0 AUTO_APPLY_LIVE=False

## Final Scorecard
- Trades=124
- WinRate=43.5484%
- Net_bp=-27.7254
- PF=0.9182
- AvgHold_s=35.3042

## Payoff Structure
- avg_win_bp=5.7597
- avg_loss_bp=-4.8393
- payoff_ratio=1.1902
- breakeven_wr_pct=45.6579
- wr_gap_pp=-2.1096
- tags=[]

## Toxicity / Regime (Loss vs Win)
- feature_join=INSUFFICIENT_DATA
- comparisons={"hold_sec": {"win_mean": 44.7587, "loss_mean": 28.0107, "delta_loss_minus_win": -16.748}, "ofi": {"status": "INSUFFICIENT_DATA"}}
- tags=[]

## PROT Inverse Effect
- {"applicable": false}

## Failed Signature (factory block)
- failed_signature=`CH|GENERIC_UNDERWATER`
- failure_tags=['GENERIC_UNDERWATER']

## Lesson (fact)
- Strategy `CH_20261116150537_WOBIMM4X2_HIGH_QUEUE_DEPLETION` met prune gate (Trades>=100 & Net<-20.0bp or WR<42.0% & Net<0).
- Primary tags: GENERIC_UNDERWATER

## Recurrence Prevention
- Do not regenerate challengers matching `failed_signature=CH|GENERIC_UNDERWATER`.
- Recorded in `data/audit/failed_structure_signatures.jsonl` (append-only).
