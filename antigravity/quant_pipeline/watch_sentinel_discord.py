#!/usr/bin/env python3
"""
Sentinel Discord Observer Watcher
=================================
Monitors sentinel_shadow_observe.jsonl in real-time and forwards
comparison events and critical disaster evacuations to Discord.
"""

import os
import sys
import time
import json

BASE_DIR = "/home/azureuser/antigravity"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier

LOG_PATH = os.path.join(BASE_DIR, "data", "mm_research", "sentinel_shadow_observe.jsonl")

def tail_sentinel_log():
    notifier = QuantDiscordNotifier()
    print(f"Starting Sentinel Discord Watcher on {LOG_PATH}...", flush=True)

    if not os.path.exists(LOG_PATH):
        print(f"Log file {LOG_PATH} does not exist yet. Waiting...", flush=True)
        while not os.path.exists(LOG_PATH):
            time.sleep(1.0)

    with open(LOG_PATH, "r", encoding="utf-8") as f:
        # Seek to end
        f.seek(0, os.SEEK_END)

        while True:
            line = f.readline()
            if not line:
                time.sleep(1.0)
                continue

            try:
                rec = json.loads(line)
                event = rec.get("event")
                data = rec.get("data", {})

                if event == "SHADOW_POSITION_COMPARISON":
                    print(f"Forwarding comparison to Discord: Trade #{data.get('trade_id')}", flush=True)
                    notifier.post_sentinel_trade_event(data)
                elif event == "SHADOW_EXIT_TRIGGER":
                    # Print locally
                    print(f"Observed Shadow Trigger: Trade #{data.get('trade_id')} ({data.get('trigger_type')})", flush=True)

            except Exception as e:
                print(f"[ERROR] Error processing log line: {e}", file=sys.stderr, flush=True)

if __name__ == "__main__":
    tail_sentinel_log()
