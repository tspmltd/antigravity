# FIX_PRUNE Post-Mortem — `CH_20261118150552_MS1X2_HIGH_QUEUE_DEPLETION`

- **pruned_jst**: `2026-11-19T00:06:27.540837+09:00`
- **status**: `PRUNED`
- **governance**: LIVE=OFF WIRE=NO ENFORCE=0 AUTO_APPLY_LIVE=False

## Final Scorecard
- Trades=101
- WinRate=44.5545%
- Net_bp=-94.1908
- PF=0.666
- AvgHold_s=34.611

## Payoff Structure
- avg_win_bp=4.1732
- avg_loss_bp=-5.0354
- payoff_ratio=0.8288
- breakeven_wr_pct=54.6818
- wr_gap_pp=-10.1273
- tags=['PAYOFF_COLLAPSE_KOTSUKOTSU_DOKAN', 'BELOW_BREAKEVEN_WR']

## Toxicity / Regime (Loss vs Win)
- feature_join=INSUFFICIENT_DATA
- comparisons={"hold_sec": {"win_mean": 41.9236, "loss_mean": 28.7348, "delta_loss_minus_win": -13.1887}, "ofi": {"status": "INSUFFICIENT_DATA"}}
- tags=[]

## PROT Inverse Effect
- {"applicable": false}

## Failed Signature (factory block)
- failed_signature=`CH|BELOW_BREAKEVEN_WR+PAYOFF_COLLAPSE_KOTSUKOTSU_DOKAN+STRUCTURE_ASYMMETRIC_LOSS`
- failure_tags=['BELOW_BREAKEVEN_WR', 'PAYOFF_COLLAPSE_KOTSUKOTSU_DOKAN', 'STRUCTURE_ASYMMETRIC_LOSS']

## Lesson (fact)
- Strategy `CH_20261118150552_MS1X2_HIGH_QUEUE_DEPLETION` met prune gate (Trades>=100 & Net<-20.0bp or WR<42.0% & Net<0).
- Primary tags: BELOW_BREAKEVEN_WR, PAYOFF_COLLAPSE_KOTSUKOTSU_DOKAN, STRUCTURE_ASYMMETRIC_LOSS

## Recurrence Prevention
- Do not regenerate challengers matching `failed_signature=CH|BELOW_BREAKEVEN_WR+PAYOFF_COLLAPSE_KOTSUKOTSU_DOKAN+STRUCTURE_ASYMMETRIC_LOSS`.
- Recorded in `data/audit/failed_structure_signatures.jsonl` (append-only).
