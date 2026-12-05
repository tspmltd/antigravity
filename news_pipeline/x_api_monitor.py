import os
import json
import logging
from datetime import datetime, timezone, timedelta
from antigravity.risk_guard.notifier import DiscordNotifier

JST = timezone(timedelta(hours=9))
X_DAILY_STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "x_global_daily_state.json")
MONTHLY_BUDGET_USD = float(os.getenv("X_API_MONTHLY_BUDGET_USD", "100.0"))
COST_PER_POST_USD = float(os.getenv("X_API_COST_PER_POST_USD", "0.067")) # $100 / 1500 posts = ~0.067

def check_x_api_usage():
    logger = logging.getLogger("x_api_monitor")
    if not os.path.exists(X_DAILY_STATE_PATH):
        return
        
    try:
        with open(X_DAILY_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        
        # Since we only track daily count easily, let's look at all files or just estimate based on daily
        # A more robust way would be keeping a monthly tracker. Let's create one.
    except Exception as e:
        pass
