#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Discord webhooks for TF2B_WOBI paper and TF2B_WOBI3 LIVE PnL.

Paper (WOBI / WOBI2 / WOBI3 / WOBI5 dryrun): DISCORD_TF2B_WOBI_WEBHOOK_URL.
LIVE 1h + 00:00 JST cumulative: DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL.
Neither goes to the MM channel.
"""
from __future__ import annotations

import os

DEFAULT_TF2B_WOBI_DISCORD_WEBHOOK_URL = (
    "https://discord.com/api/webhooks/1562675909276991543/"
    "MqAEMhpxo0xJmQXsM6dVTjM_5wYcket-l0LGRLHAZRD8P_OV-IbW6b8kvg6q-azVl18D"
)

def tf2b_discord_webhook_url() -> str:
    return (
        os.environ.get("DISCORD_TF2B_WOBI_WEBHOOK_URL")
        or DEFAULT_TF2B_WOBI_DISCORD_WEBHOOK_URL
    ).strip()


def tf2b_wobi3_live_webhook_url() -> str:
    # All LIVE lanes share the canonical LIVE webhook.
    from antigravity.quant_pipeline.live_discord import live_discord_webhook_url

    return live_discord_webhook_url()


TF2B_DISCORD_WEBHOOK_URL = tf2b_discord_webhook_url()
TF2B_WOBI3_LIVE_WEBHOOK_URL = tf2b_wobi3_live_webhook_url()
