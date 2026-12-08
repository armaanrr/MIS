import argparse
import logging
import os
import time
from datetime import datetime, timedelta

import pytz
import requests
from dotenv import load_dotenv

from config import get_sheet_handle, YESTERDAY, get_completed_week_range

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

MUX_TOKEN_ID = os.getenv("MUX_TOKEN_ID")
MUX_TOKEN_SECRET = os.getenv("MUX_TOKEN_SECRET")

# ======================= SETTINGS =======================
TIMEZONE = "Asia/Kolkata"

BREAKDOWN_URL = "https://api.mux.com/data/v1/metrics/{metric}/breakdown"
OVERALL_URL = "https://api.mux.com/data/v1/metrics/{metric}/overall"
CANDIDATE_METRICS = ["playing_time", "video_startup_time"]
CANDIDATE_DIMENSIONS = ["video_series", "custom_1"]

PAGE_SIZE = 100
MAX_PAGES = 10
REQUEST_RETRIES = 3

TOP_N = 5
NAMES_START_ROW = 98     # Rows 98-102: Top 5 Completed (Series Names)
HOURS_START_ROW = 103    # Rows 103-107: Top 5 Time Spent (Hours)
RANK_NAMES_BY = "hours"

WATCH_TIME_ROW = 55
REBUFFER_PCT_ROW = 84        # Row 84: Rebuffer Percentage
SMOOTHNESS_ROW = 85          # Row 85: Smoothness
VIEWER_EXPERIENCE_ROW = 86   # Row 86: Overall Viewer Experience

COL_TODAY = "B"
COL_YESTERDAY = "C"
COL_MTD = "D"
COL_WEEKLY = "E"
# ========================================================


def make_session():
    if not MUX_TOKEN_ID or not MUX_TOKEN_SECRET:
        raise RuntimeError("MUX_TOKEN_ID / MUX_TOKEN_SECRET missing in .env")
    session = requests.Session()
    session.auth = (MUX_TOKEN_ID, MUX_TOKEN_SECRET)
    return session


def _get(session, url, params):
    last = None
    for attempt in range(1, REQUEST_RETRIES + 1):
        try:
            resp = session.get(url, params=params, timeout=60)
        except requests.RequestException as exc:
            last = str(exc)
            logging.warning(f"Network error (attempt {attempt}): {exc}")
            time.sleep(2 * attempt)
            continue
        if resp.status_code in (429, 500, 502, 503, 504):
            last = f"{resp.status_code}: {resp.text[:200]}"
            logging.warning(f"Mux transient error (attempt {attempt}): {last}")
            time.sleep(2 * attempt)
            continue
        return resp
    raise RuntimeError(f"Mux request failed after {REQUEST_RETRIES} attempts: {last}")


def _window(tz, start_naive, end_naive):
    start = tz.localize(start_naive)
    end = tz.localize(end_naive)
    start_epoch = int(start.timestamp())
    end_epoch = min(int(end.timestamp()), int(time.time()))
    label = f"{start.strftime('%d-%b-%Y %H:%M')} to {end.strftime('%d-%b-%Y %H:%M')} ({TIMEZONE})"
    return [start_epoch, end_epoch], label


def get_weekly_timeframe(target_date):
    tz = pytz.timezone(TIMEZONE)
    day = target_date.day

    if day <= 7:
        start_day, col = 1, "B"     # Week 1
    elif day <= 14:
        start_day, col = 8, "C"     # Week 2
    elif day <= 21:
        start_day, col = 15, "D"    # Week 3
    else:
        start_day, col = 22, "E"    # Week 4

    start_naive = datetime(target_date.year, target_date.month, start_day)
    end_naive = datetime(target_date.year, target_date.month, target_date.day) + timedelta(days=1)
    timeframe, label = _window(tz, start_naive, end_naive)
    return col, timeframe, label


def get_range_timeframe(start_date, end_date):
    tz = pytz.timezone(TIMEZONE)
    start_naive = datetime(start_date.year, start_date.month, start_date.day)
    end_naive = datetime(end_date.year, end_date.month, end_date.day) + timedelta(days=1)
    return _window(tz, start_naive, end_naive)


def _fetch_all_pages(session, metric, dimension, timeframe):
    url = BREAKDOWN_URL.format(metric=metric)
    items = []
    for page in range(1, MAX_PAGES + 1):
        params = {
            "group_by": dimension,
            "timeframe[]": timeframe,
            "order_by": "views",
            "order_direction": "desc",
            "limit": PAGE_SIZE,
            "page": page,
        }
        if metric == "playing_time":
            params["measurement"] = "sum"

        resp = _get(session, url, params)
        if resp.status_code != 200:
            return [], f"metric={metric} dimension={dimension} -> {resp.status_code}: {resp.text[:300]}"

        batch = resp.json().get("data", [])
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
    return items, None


def _to_hours(items, metric):
    use_value = metric == "playing_time" and all(i.get("value") is not None for i in items)

    if use_value:
        sum_value = sum(i.get("value") or 0 for i in items)
        sum_watch = sum(i.get("total_watch_time") or 0 for i in items)
        if sum_watch > 0 and not (0.5 <= sum_value / sum_watch <= 1.5):
            use_value = False

    field = "value" if use_value else "total_watch_time"

    unique = {}
    for item in items:
        name = (item.get("field") or "Unknown Series").strip()
        if name in unique:
            continue
        ms = item.get(field) or 0
        unique[name] = (name, round(ms / 3600000.0, 2), item.get("views") or 0)
    return list(unique.values())


def fetch_series_breakdown(session, timeframe):
    last_error = None
    for dimension in CANDIDATE_DIMENSIONS:
        for metric in CANDIDATE_METRICS:
            items, error = _fetch_all_pages(session, metric, dimension, timeframe)
            if error:
                last_error = error
                continue
            if not items:
                last_error = f"metric={metric} dimension={dimension} returned no rows"
                continue

            return _to_hours(items, metric)

    raise RuntimeError(f"Could not fetch Mux breakdown. Last error: {last_error}")


def update_weekly_top5(sheet, target_date, dry_run):
    col, timeframe, label = get_weekly_timeframe(target_date)
    logging.info(f"[Top 5] Extracting Mux Engagement for [{label}] into Column {col}")

    rows = fetch_series_breakdown(make_session(), timeframe)

    by_hours = sorted(rows, key=lambda r: r[1], reverse=True)[:TOP_N]
    by_views = sorted(rows, key=lambda r: r[2], reverse=True)[:TOP_N]
    name_source = by_views if RANK_NAMES_BY == "views" else by_hours

    names = [[name_source[i][0] if i < len(name_source) else "-"] for i in range(TOP_N)]
    hours = [[by_hours[i][1] if i < len(by_hours) else 0.0] for i in range(TOP_N)]

    names_range = f"{col}{NAMES_START_ROW}:{col}{NAMES_START_ROW + TOP_N - 1}"
    hours_range = f"{col}{HOURS_START_ROW}:{col}{HOURS_START_ROW + TOP_N - 1}"

    if dry_run:
        logging.info(f"[Top 5] DRY RUN - Names {names_range}: {names} | Hours {hours_range}: {hours}")
        return

    sheet.update(range_name=names_range, values=names, value_input_option="USER_ENTERED")
    sheet.update(range_name=hours_range, values=hours, value_input_option="USER_ENTERED")

    logging.info(f"[Top 5] Populated Names in {names_range} and Hours in {hours_range}")


def fetch_mux_overall_metric(session, metric_name, timeframe, measurement=None):
    url = OVERALL_URL.format(metric=metric_name)
    params = {"timeframe[]": timeframe}
    if measurement:
        params["measurement"] = measurement

    resp = _get(session, url, params)
    if resp.status_code != 200:
        if metric_name == "viewer_experience_score":
            return fetch_mux_overall_metric(session, "overall_score", timeframe, measurement)
        raise RuntimeError(f"Failed fetching {metric_name}: {resp.status_code} - {resp.text[:300]}")

    data = resp.json().get("data") or {}
    value = data.get("value")

    if value is None and "total_watch_time" in data:
        value = data.get("total_watch_time")

    return value


def fetch_total_playing_hours(session, timeframe):
    ms = fetch_mux_overall_metric(session, "playing_time", timeframe, measurement="sum")
    if ms is not None:
        return round(ms / 3600000.0, 2)
    raise RuntimeError("Could not fetch total playing time.")


def fetch_qoe_metrics(session, timeframe):
    qoe = {}
    try:
        rebuffer_pct = fetch_mux_overall_metric(session, "rebuffer_percentage", timeframe)
        if rebuffer_pct is not None:
            val = float(rebuffer_pct)
            num = round(val * 100, 2) if val <= 1.0 else round(val, 2)
            qoe["rebuffer_pct"] = f"{num:.2f}%"
        else:
            qoe["rebuffer_pct"] = None
    except Exception as e:
        logging.warning(f"Could not fetch Rebuffer percentage: {e}")
        qoe["rebuffer_pct"] = None

    try:
        smoothness = fetch_mux_overall_metric(session, "smoothness_score", timeframe)
        if smoothness is not None:
            val = float(smoothness)
            qoe["smoothness"] = round(val * 100, 2) if val <= 1.0 else round(val, 2)
        else:
            qoe["smoothness"] = None
    except Exception as e:
        logging.warning(f"Could not fetch Smoothness score: {e}")
        qoe["smoothness"] = None

    try:
        exp_score = fetch_mux_overall_metric(session, "viewer_experience_score", timeframe)
        if exp_score is not None:
            val = float(exp_score)
            qoe["viewer_experience"] = round(val * 100, 2) if val <= 1.0 else round(val, 2)
        else:
            qoe["viewer_experience"] = None
    except Exception as e:
        logging.warning(f"Could not fetch Viewer Experience score: {e}")
        qoe["viewer_experience"] = None

    return qoe


def update_daily_watch_time(sheet, target_date, dry_run):
    d1 = target_date
    d2 = d1 - timedelta(days=1)
    month_start = d1.replace(day=1)

    plan = [
        (COL_TODAY, "D-1", d1, d1),
        (COL_YESTERDAY, "D-2", d2, d2),
        (COL_MTD, "MTD", month_start, d1),
    ]

    is_week_done, w_start, w_end = get_completed_week_range(d1)
    if is_week_done:
        logging.info(f"[Daily Metrics] Completed Week detected ({w_start} to {w_end}) -> Evaluating Column E...")
        plan.append((COL_WEEKLY, "Weekly", w_start, w_end))

    session = make_session()
    results = {}
    errors = []

    for col, name, start, end in plan:
        try:
            timeframe, label = get_range_timeframe(start, end)

            hours = fetch_total_playing_hours(session, timeframe)
            results[f"{col}{WATCH_TIME_ROW}"] = hours

            qoe = fetch_qoe_metrics(session, timeframe)
            if qoe["rebuffer_pct"] is not None:
                results[f"{col}{REBUFFER_PCT_ROW}"] = qoe["rebuffer_pct"]
            if qoe["smoothness"] is not None:
                results[f"{col}{SMOOTHNESS_ROW}"] = qoe["smoothness"]
            if qoe["viewer_experience"] is not None:
                results[f"{col}{VIEWER_EXPERIENCE_ROW}"] = qoe["viewer_experience"]

        except Exception as exc:
            logging.error(f"[Daily Metrics] {name} (Col {col}) failed: {exc}")
            errors.append(name)

    if dry_run:
        logging.info(f"[Daily Metrics] DRY RUN - would write: {results}")
    else:
        for cell, val in results.items():
            sheet.update(range_name=cell, values=[[val]], value_input_option="USER_ENTERED")
            logging.info(f"[Daily Metrics] Populated {cell} = {val}")

    if errors:
        raise RuntimeError(f"Daily metrics failed for: {', '.join(errors)}")


def run_mux_pipeline(target_date=None, dry_run=False):
    target_date = target_date or (YESTERDAY.date() if isinstance(YESTERDAY, datetime) else YESTERDAY)
    sheet = None if dry_run else get_sheet_handle()

    failures = []
    for step in (update_weekly_top5, update_daily_watch_time):
        try:
            step(sheet, target_date, dry_run)
        except Exception:
            logging.exception(f"{step.__name__} failed")
            failures.append(step.__name__)

    if failures:
        raise SystemExit(f"Failed steps: {', '.join(failures)}")
    logging.info("All Mux steps completed successfully")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Push Mux engagement & QoE metrics into the MIS sheet")
    parser.add_argument("--date", help="Target day YYYY-MM-DD (default: YESTERDAY from config)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and log only; do not write to the sheet")
    args = parser.parse_args()

    target = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else None
    run_mux_pipeline(target_date=target, dry_run=args.dry_run)
