"""Shared response/request schema constants for system endpoints."""

from __future__ import annotations


SYSTEM_SETTING_DEFAULTS: dict[str, object] = {
    "theme": "dark",
    "max_running_tasks": 1,
    "log_level": "INFO",
    "block_unreviewed_skills": False,
    "budget_defaults": {},
    "report_defaults": {},
    "planner_fallback_tick_s": 30,
    "planner_debounce_s": 2,
    "brand_name": "Mendicant",
}

PROXY_SETTING_DEFAULTS: dict[str, object] = {
    "proxy_enabled": False,
    "proxy_auto_bind": False,
    "capture_binary_bodies": True,
    "max_traffic_body_bytes": 1_048_576,
    "proxy_outbound": "",
}


