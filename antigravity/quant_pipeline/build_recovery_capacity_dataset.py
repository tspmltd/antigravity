#!/usr/bin/env python3
"""
Robust Resume-Capable Recovery Capacity Dataset Generator
=========================================================
Generates daily partitioned parquet datasets in OUT_DIR/daily/
Features:
  - Resumes automatically if date already exists
  - Handles corrupted parquet files gracefully
  - Concatenates all daily parquets into final full dataset
"""
import glob
import os
import sys
import duckdb
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
OUT_DIR = os.path.join(BASE_DIR, "data", "mm_research", "recovery_capacity_dataset")
DAILY_DIR = os.path.join(OUT_DIR, "daily")
os.makedirs(DAILY_DIR, exist_ok=True)

def process_single_date(d_path: str, max_samples: int = 1500) -> None:
    d_name = os.path.basename(d_path)
    date_str = d_name.replace("date=", "")
    out_file = os.path.join(DAILY_DIR, f"rc_{date_str}.parquet")
    
    if os.path.exists(out_file):
        print(f"[{date_str}] Already exists -> skipping.")
        return

    con = duckdb.connect()
    parquet_files = sorted(glob.glob(f"{d_path}/*.parquet"))
    if not parquet_files:
        print(f"[{date_str}] No parquet files.")
        return

    # To avoid single corrupted file aborting whole day, scan safely
    try:
        query = f"""
        SELECT timestamp, mid_price, micro_price, micro_dev,
               bid_depth_1, ask_depth_1, total_bid_depth, total_ask_depth,
               imbalance, taker_volume_bid, taker_volume_ask, taker_aggressiveness,
               cancel_rate, refill_rate
        FROM parquet_scan('{d_path}/*.parquet')
        ORDER BY timestamp ASC
        """
        df_day = con.execute(query).df()
    except Exception as e:
        print(f"[{date_str}] DuckDB scan failed: {e}. Trying individual file reading...")
        # fallback to reading valid individual files
        valid_dfs = []
        for pf in parquet_files:
            try:
                sub_df = pd.read_parquet(pf, columns=[
                    "timestamp", "mid_price", "micro_price", "micro_dev",
                    "bid_depth_1", "ask_depth_1", "total_bid_depth", "total_ask_depth",
                    "imbalance", "taker_volume_bid", "taker_volume_ask", "taker_aggressiveness",
                    "cancel_rate", "refill_rate"
                ])
                valid_dfs.append(sub_df)
            except Exception:
                continue
        if not valid_dfs:
            print(f"[{date_str}] No valid parquet files readable.")
            return
        df_day = pd.concat(valid_dfs, ignore_index=True).sort_values("timestamp").reset_index(drop=True)

    if len(df_day) < 100:
        print(f"[{date_str}] Too few ticks ({len(df_day)}).")
        return

    n_ticks = len(df_day)
    step = max(1, n_ticks // max_samples)
    sample_indices = np.arange(0, n_ticks - 20, step)

    ts_arr = df_day["timestamp"].values
    mid_arr = df_day["mid_price"].values

    samples = []
    for idx in sample_indices:
        t0_ts = ts_arr[idx]
        t0_mid = mid_arr[idx]
        if t0_mid <= 0:
            continue

        t15_ts = t0_ts + 15000
        future_idx = np.searchsorted(ts_arr, t15_ts, side="right")
        if future_idx <= idx + 1:
            continue

        fut_mids = mid_arr[idx : future_idx]
        fut_ts = ts_arr[idx : future_idx]

        ret_bp = (fut_mids - t0_mid) / t0_mid * 10000.0
        mae_15 = float(np.min(ret_bp))
        mfe_15 = float(np.max(ret_bp))

        drop_indices = np.where(ret_bp <= -1.0)[0]
        if len(drop_indices) == 0:
            label = 0 # RESILIENT
        else:
            first_drop_idx = drop_indices[0]
            after_drop = ret_bp[first_drop_idx:]
            after_ts = fut_ts[first_drop_idx:]
            rec_indices = np.where(after_drop >= 0.0)[0]
            if len(rec_indices) > 0:
                first_rec_ts = after_ts[rec_indices[0]]
                rec_sec = (first_rec_ts - t0_ts) / 1000.0
                if rec_sec <= 5.0:
                    label = 0 # RESILIENT
                elif rec_sec <= 15.0:
                    label = 1 # RECOVER
                else:
                    label = 2 # BREAKDOWN
            else:
                label = 2 # BREAKDOWN

        row = df_day.iloc[idx].to_dict()
        row["date"] = date_str
        row["mae_15"] = round(mae_15, 3)
        row["mfe_15"] = round(mfe_15, 3)
        row["target_label"] = label
        samples.append(row)

    day_df = pd.DataFrame(samples)
    day_df["depth_ratio"] = day_df["bid_depth_1"] / (day_df["ask_depth_1"] + 1e-5)
    day_df["total_depth_ratio"] = day_df["total_bid_depth"] / (day_df["total_ask_depth"] + 1e-5)
    day_df["flow_imbalance"] = (day_df["taker_volume_bid"] - day_df["taker_volume_ask"]) / (day_df["taker_volume_bid"] + day_df["taker_volume_ask"] + 1e-5)
    day_df["refill_cancel_ratio"] = day_df["refill_rate"] / (day_df["cancel_rate"] + 1e-5)

    day_df.to_parquet(out_file, index=False)
    counts = day_df["target_label"].value_counts().to_dict()
    print(f"[{date_str}] Saved {len(day_df)} samples to {out_file}. L0={counts.get(0,0)}, L1={counts.get(1,0)}, L2={counts.get(2,0)}")

def main():
    date_dirs = sorted(glob.glob(os.path.join(DATA_DIR, "date=*")))
    print(f"Processing {len(date_dirs)} dates...")
    for d_path in date_dirs:
        process_single_date(d_path)

    # Combine all
    all_daily = sorted(glob.glob(os.path.join(DAILY_DIR, "rc_*.parquet")))
    print(f"\nCombining {len(all_daily)} daily files into full dataset...")
    if all_daily:
        dfs = [pd.read_parquet(f) for f in all_daily]
        full_df = pd.concat(dfs, ignore_index=True)
        final_parquet = os.path.join(OUT_DIR, "recovery_capacity_full_dataset.parquet")
        full_df.to_parquet(final_parquet, index=False)
        print(f"Successfully generated {final_parquet} with {len(full_df)} total samples!")
        print(f"Overall Label Distribution:\n{full_df['target_label'].value_counts(normalize=True)}")

if __name__ == "__main__":
    main()
