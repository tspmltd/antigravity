# FIX_PRUNE Post-Mortem — `MS1x2_PROT_MLB`

- **pruned_jst**: `2026-11-25T15:05:32.832917+09:00`
- **status**: `PRUNED`
- **governance**: LIVE=OFF WIRE=NO ENFORCE=0 AUTO_APPLY_LIVE=False

## Final Scorecard
- Trades=100
- WinRate=36.0%
- Net_bp=-93.8398
- PF=0.7974
- AvgHold_s=43.9653

## Payoff Structure
- avg_win_bp=10.2572
- avg_loss_bp=-7.2359
- payoff_ratio=1.4175
- breakeven_wr_pct=41.3644
- wr_gap_pp=-5.3644
- tags=['BELOW_BREAKEVEN_WR']

## Toxicity / Regime (Loss vs Win)
- feature_join=INSUFFICIENT_DATA
- comparisons={"hold_sec": {"win_mean": 67.5919, "loss_mean": 30.6753, "delta_loss_minus_win": -36.9166}, "ofi": {"status": "INSUFFICIENT_DATA"}}
- tags=[]

## PROT Inverse Effect
- {"applicable": false}

## Failed Signature (factory block)
- failed_signature=`MS1x2|BELOW_BREAKEVEN_WR`
- failure_tags=['BELOW_BREAKEVEN_WR']

## Lesson (fact)
- Strategy `MS1x2_PROT_MLB` met prune gate (Trades>=100 & Net<-20.0bp or WR<42.0% & Net<0).
- Primary tags: BELOW_BREAKEVEN_WR

## Recurrence Prevention
- Do not regenerate challengers matching `failed_signature=MS1x2|BELOW_BREAKEVEN_WR`.
- Recorded in `data/audit/failed_structure_signatures.jsonl` (append-only).
