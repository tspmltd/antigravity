#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared Discord webhook for every MM hourly PnL post.

WOBIMM / WOBIMM2 / HONEST / WOBIMM4 / WOBIMM LIVE / WOBITAIL go here.
TF2B_* stays on tf2b_discord (not this channel).
Override with DISCORD_MM_WEBHOOK_URL.
"""
from __future__ import annotations

import os

DEFAULT_MM_DISCORD_WEBHOOK_URL = (
    "https://discord.com/api/webhooks/1565319186300014655/"
    "W_Y4z2_oZxhfuh1Is7adT8hJsbTQ9JNQ65O2yd8utNAnspENu3XmqnSvBZ6BnGti490q"
)


def mm_discord_webhook_url() -> str:
    return (
        os.environ.get("DISCORD_MM_WEBHOOK_URL")
        or os.environ.get("DISCORD_WOBIMM_WEBHOOK_URL")
        or DEFAULT_MM_DISCORD_WEBHOOK_URL
    ).strip()


MM_DISCORD_WEBHOOK_URL = mm_discord_webhook_url()
