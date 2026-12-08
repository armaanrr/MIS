import os
import re
import json
import time
import logging
from collections import defaultdict
from datetime import datetime, timedelta

import requests
from dotenv import load_dotenv

from config import get_sheet_handle, YESTERDAY, DISPLAY_DATE_STR, get_completed_week_range

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


# -------------------------------------------------------------
# 0. CONFIGURATION
# -------------------------------------------------------------
def _env(name, default=""):
    value = (os.getenv(name) or "").strip().strip('"').strip("'").strip()
    return value or default


META_ACCESS_TOKEN = _env("META_ACCESS_TOKEN")
_version = _env("META_GRAPH_API_VERSION", "v25.0")
META_GRAPH_API_VERSION = _version if _version.startswith("v") else f"v{_version}"

_base = _env("META_GRAPH_BASE_URL", "https://graph.facebook.com").rstrip("/")
META_GRAPH_BASE_URL = re.sub(r"/v\d+(\.\d+)?$", "", _base)

META_AD_ACCOUNT_IDS = [a.strip() for a in _env("META_AD_ACCOUNT_ID").split(",") if a.strip()]

# Priority order: Activations (matching Ads Manager App campaigns) -> Omni -> Mobile
DEFAULT_INSTALL_TYPES = "omni_activate_app,app_custom_event.fb_mobile_activate_app,omni_app_install,mobile_app_install"
INSTALL_TYPES = [
    t.strip()
    for t in _env("META_INSTALL_ACTION_TYPES", DEFAULT_INSTALL_TYPES).split(",")
    if t.strip()
]

REQUEST_TIMEOUT = int(_env("META_REQUEST_TIMEOUT", "60"))
MAX_ATTEMPTS = int(_env("META_MAX_ATTEMPTS", "6"))
BASE_DELAY_SEC = float(_env("META_RETRY_BASE_DELAY_SEC", "2"))
MAX_DELAY_SEC = float(_env("META_RETRY_MAX_DELAY_SEC", "120"))
MIN_PAGE_LIMIT = 5

META_RATE_LIMIT_CODES = {4, 17, 32, 613, 80000, 80001, 80002, 80003, 80004, 80005, 80006, 80008, 80009, 80014}

if not META_ACCESS_TOKEN:
    raise ValueError("META_ACCESS_TOKEN must be configured in .env")

API_ROOT = f"{META_GRAPH_BASE_URL}/{META_GRAPH_API_VERSION}"


class MetaApiError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _fetch_json(url, params=None):
    delay = BASE_DELAY_SEC
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
        try:
            body = response.json()
        except ValueError:
            raise MetaApiError(f"Meta API returned non-JSON (HTTP {response.status_code}) for {url}")

        error = body.get("error") if isinstance(body, dict) else None
        if error:
            code = error.get("code")
            message = error.get("message", "")
            if code == 190:
                raise MetaApiError(f"Meta token invalid/expired: {message}", code)
            if code in META_RATE_LIMIT_CODES and attempt < MAX_ATTEMPTS:
                logging.warning(f"Meta rate limit (code {code}), retry {attempt}/{MAX_ATTEMPTS} in {delay:.0f}s")
                time.sleep(delay)
                delay = min(delay * 2, MAX_DELAY_SEC)
                continue
            raise MetaApiError(f"Meta API error (code {code}): {message}", code)

        if not response.ok:
            raise MetaApiError(f"Meta API HTTP {response.status_code}: {response.text[:300]}")
        return body

    raise MetaApiError("Meta API: max retry attempts exceeded")


def _get_all(path, params):
    limit = int(params.get("limit", 100))
    while True:
        try:
            rows = []
            url = f"{API_ROOT}/{path.lstrip('/')}"
            query = {**params, "limit": limit, "access_token": META_ACCESS_TOKEN}
            while url:
                page = _fetch_json(url, query)
                rows.extend(page.get("data", []))
                url = page.get("paging", {}).get("next")
                query = None
            return rows
        except MetaApiError as err:
            if "reduce the amount of data" in str(err).lower() and limit > MIN_PAGE_LIMIT:
                limit = max(MIN_PAGE_LIMIT, limit // 4)
                logging.warning(f"Response too large for {path}, retrying with limit={limit}")
                continue
            raise


def pick_action(actions, types):
    """
    Selects the install count using priority fallback.
    Prevents double-counting when Meta returns both omni_app_install and mobile_app_install.
    """
    if not actions:
        return 0

    action_map = {}
    for act in actions:
        act_type = act.get("action_type")
        if act_type:
            try:
                action_map[act_type] = int(float(act.get("value", 0) or 0))
            except (TypeError, ValueError):
                action_map[act_type] = 0

    # Pick the highest-priority metric that exists and is > 0
    for action_type in types:
        if action_type in action_map and action_map[action_type] > 0:
            return action_map[action_type]

    return 0


def normalize_account_id(account_id):
    return account_id if account_id.startswith("act_") else f"act_{account_id}"


def get_ad_account_ids():
    if not META_AD_ACCOUNT_IDS:
        raise RuntimeError(
            "META_AD_ACCOUNT_ID is missing in .env. "
            "Please configure the required Meta Ad Account IDs."
        )

    ids = [normalize_account_id(a) for a in META_AD_ACCOUNT_IDS]

    logging.info(f"Fetching only configured Meta Ad Accounts: {ids}")

    return ids


def fetch_meta_insights(ad_account_id, since_str, until_str):
    """Fetches insights at campaign level to capture exact marketing dashboard attribution parity."""
    rows = _get_all(
        f"{normalize_account_id(ad_account_id)}/insights",
        {
            "level": "campaign",
            "time_increment": 1,
            "time_range": json.dumps({"since": since_str, "until": until_str}),
            "fields": "campaign_id,campaign_name,spend,actions,date_start,date_stop",
            "limit": 500,
        },
    )

    daily = {}
    for row in rows:
        date_key = row.get("date_start")
        spend = float(row.get("spend", 0) or 0)
        installs = pick_action(row.get("actions"), INSTALL_TYPES)
        if date_key in daily:
            daily[date_key]["spend"] += spend
            daily[date_key]["installs"] += installs
        else:
            daily[date_key] = {"spend": spend, "installs": installs}
    return daily


def fetch_all_accounts(ad_account_ids, since_str, until_str):
    combined = defaultdict(lambda: {"spend": 0.0, "installs": 0})
    for account_id in ad_account_ids:
        account_data = fetch_meta_insights(account_id, since_str, until_str)
        logging.info(f"{account_id}: fetched {len(account_data)} day(s) of data")
        for date_key, values in account_data.items():
            combined[date_key]["spend"] += values["spend"]
            combined[date_key]["installs"] += values["installs"]
    return combined


# -------------------------------------------------------------
# MASTER RUNNER
# -------------------------------------------------------------
def run_meta_pipeline():
    logging.info(f"Extracting Meta Ads Metrics for D-1 ({DISPLAY_DATE_STR})...")
    logging.info(f"Install action priority: {INSTALL_TYPES}")

    ad_account_ids = get_ad_account_ids()

    d1_date = YESTERDAY.date() if isinstance(YESTERDAY, datetime) else YESTERDAY
    d2_date = d1_date - timedelta(days=1)
    month_start = datetime(d1_date.year, d1_date.month, 1).date()

    since_str = month_start.strftime("%Y-%m-%d")
    until_str = d1_date.strftime("%Y-%m-%d")
    d1_str = d1_date.strftime("%Y-%m-%d")
    d2_str = d2_date.strftime("%Y-%m-%d")

    is_week_done, w_start, w_end = get_completed_week_range(d1_date)

    fetch_since = min(since_str, d2_str)
    if is_week_done:
        fetch_since = min(fetch_since, w_start.strftime("%Y-%m-%d"))

    daily_data = fetch_all_accounts(ad_account_ids, fetch_since, until_str)

    d1_installs = daily_data.get(d1_str, {}).get("installs", 0)
    d1_spend = round(daily_data.get(d1_str, {}).get("spend", 0.0), 2)

    d2_installs = daily_data.get(d2_str, {}).get("installs", 0)
    d2_spend = round(daily_data.get(d2_str, {}).get("spend", 0.0), 2)

    mtd_items = [v for k, v in daily_data.items() if since_str <= k <= until_str]
    mtd_installs = sum(item["installs"] for item in mtd_items)
    mtd_spend = round(sum(item["spend"] for item in mtd_items), 2)

    logging.info(f"Paid Downloads - Meta -> D-1 (B14): {d1_installs}, D-2 (C14): {d2_installs}, MTD (D14): {mtd_installs}")
    logging.info(f"Meta Spend (INR) -> D-1 (B40): {d1_spend}, D-2 (C40): {d2_spend}, MTD (D40): {mtd_spend}")

    sheet = get_sheet_handle()

    if is_week_done:
        w_start_str = w_start.strftime("%Y-%m-%d")
        w_end_str = w_end.strftime("%Y-%m-%d")
        week_items = [v for k, v in daily_data.items() if w_start_str <= k <= w_end_str]
        weekly_installs = sum(item["installs"] for item in week_items)
        weekly_spend = round(sum(item["spend"] for item in week_items), 2)
        
        logging.info(f"Completed Week Meta -> Installs (E14): {weekly_installs}, Spend (E40): {weekly_spend}")

        sheet.update(range_name="B14:E14", values=[[d1_installs, d2_installs, mtd_installs, weekly_installs]], value_input_option="USER_ENTERED")
        sheet.update(range_name="B40:E40", values=[[d1_spend, d2_spend, mtd_spend, weekly_spend]], value_input_option="USER_ENTERED")
    else:
        sheet.update(range_name="B14:D14", values=[[d1_installs, d2_installs, mtd_installs]], value_input_option="USER_ENTERED")
        sheet.update(range_name="B40:D40", values=[[d1_spend, d2_spend, mtd_spend]], value_input_option="USER_ENTERED")

    logging.info(f"Successfully populated Rows 14 and 40 in '01_Manual_Inputs' for {DISPLAY_DATE_STR}!")


if __name__ == "__main__":
    run_meta_pipeline()