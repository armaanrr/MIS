import os
import io
import gzip
import csv
import time
import logging
from datetime import datetime, timedelta

import jwt
import requests
from dotenv import load_dotenv

from config import get_sheet_handle, YESTERDAY, DISPLAY_DATE_STR, get_completed_week_range

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# Load environment configurations
KEY_ID = os.getenv("APP_STORE_KEY_ID")
ISSUER_ID = os.getenv("APP_STORE_ISSUER_ID")
KEY_FILE = os.getenv("APP_STORE_PRIVATE_KEY_FILE")
IOS_APP_ID = os.getenv("IOS_APP_ID")
VENDOR_NUMBER = os.getenv("APP_STORE_VENDOR_NUMBER", "").strip()

# Sheet Rows
IOS_REVENUE_ROW = 21  # Row 21: IAP Revenue – iOS (INR)
IOS_RATING_ROW = 80   # Row 80: App Store Rating

# Comprehensive FX Rate Conversion to INR
FX_RATES_TO_INR = {
    "INR": 1.0,
    "USD": 84.0,   # US Dollar
    "EUR": 91.5,   # Euro
    "GBP": 109.0,  # British Pound
    "CAD": 61.5,   # Canadian Dollar
    "AUD": 55.0,   # Australian Dollar
    "SGD": 62.0,   # Singapore Dollar
    "AED": 22.8,   # UAE Dirham
    "SAR": 22.3,   # Saudi Riyal
    "MYR": 18.2,   # Malaysian Ringgit
    "QAR": 23.0,   # Qatari Riyal
    "BRL": 15.0,   # Brazilian Real
    "PKR": 0.30,   # Pakistani Rupee
}


# -------------------------------------------------------------
# 1. GENERATE APP STORE CONNECT JWT TOKEN
# -------------------------------------------------------------
def get_app_store_jwt():
    if not KEY_FILE or not os.path.exists(KEY_FILE):
        raise FileNotFoundError(f"Apple Auth Key file missing or path incorrect: '{KEY_FILE}'")

    with open(KEY_FILE, "r") as f:
        private_key = f.read()

    header = {
        "alg": "ES256",
        "kid": KEY_ID,
        "typ": "JWT"
    }

    payload = {
        "iss": ISSUER_ID,
        "iat": int(time.time()),
        "exp": int(time.time()) + (20 * 60),  # Valid for 20 minutes
        "aud": "appstoreconnect-v1"
    }

    return jwt.encode(payload, private_key, algorithm="ES256", headers=header)


# -------------------------------------------------------------
# 2. FETCH APP STORE LIVE RATING (iTunes Lookup API)
# -------------------------------------------------------------
def fetch_app_store_rating():
    url = f"https://itunes.apple.com/lookup?id={IOS_APP_ID}&country=in"
    response = requests.get(url, timeout=30)
    data = response.json()

    results = data.get("results", [])
    if not results:
        raise ValueError(f"No App Store app found for ID: {IOS_APP_ID}")

    rating = round(float(results[0].get("averageUserRating", 0.0)), 2)
    logging.info(f"Source of Truth App Store Rating: {rating}")
    return rating


# -------------------------------------------------------------
# 3. DOWNLOAD & PARSE SINGLE DAY APP STORE SALES REPORT
# -------------------------------------------------------------
def download_sales_report_for_date(eval_date, headers):
    """Downloads TSV GZIP sales report for a specific date and calculates Net INR Proceeds."""
    report_date_str = eval_date.strftime("%Y-%m-%d") if isinstance(eval_date, (datetime, datetime.date)) else str(eval_date)
    url = (
        "https://api.appstoreconnect.apple.com/v1/salesReports"
        "?filter[frequency]=DAILY"
        "&filter[reportType]=SALES"
        "&filter[reportSubType]=SUMMARY"
        f"&filter[vendorNumber]={VENDOR_NUMBER}"
        f"&filter[reportDate]={report_date_str}"
    )

    response = requests.get(url, headers=headers, timeout=60)
    if response.status_code != 200:
        return 0.0, False

    try:
        compressed_bytes = response.content
        decompressed_text = gzip.decompress(compressed_bytes).decode("utf-8")
        reader = csv.DictReader(io.StringIO(decompressed_text), delimiter="\t")
        
        daily_inr_proceeds = 0.0
        rows_parsed = 0

        for row in reader:
            rows_parsed += 1
            try:
                units = float(row.get("Units", 0) or 0)
                proceeds = float(row.get("Developer Proceeds", 0) or 0)
                currency = (row.get("Currency of Proceeds") or "INR").strip().upper()
            except (TypeError, ValueError):
                continue

            # Skip non-monetary transactions (updates, redownloads, free trials)
            if units == 0 or proceeds == 0:
                continue

            # Multi-currency conversion to INR
            multiplier = FX_RATES_TO_INR.get(currency, 84.0)
            daily_inr_proceeds += (units * proceeds * multiplier)

        daily_inr_proceeds = round(daily_inr_proceeds, 2)
        logging.info(f"Successfully parsed App Store report for {report_date_str} ({rows_parsed} rows) -> Net INR: {daily_inr_proceeds}")
        return daily_inr_proceeds, True

    except Exception as e:
        logging.error(f"Error processing App Store report for {report_date_str}: {e}")
        return 0.0, False


# -------------------------------------------------------------
# 4. CALCULATE D-1, D-2, MTD, AND WEEKLY IAP REVENUE
# -------------------------------------------------------------
def fetch_ios_iap_revenue():
    if not VENDOR_NUMBER:
        logging.error("APP_STORE_VENDOR_NUMBER is not set in .env!")
        return 0.0, 0.0, 0.0, None, None

    token = get_app_store_jwt()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/a-gzip, application/json"
    }

    # Target D-1
    d1_target = YESTERDAY.date() if isinstance(YESTERDAY, datetime) else YESTERDAY
    
    # Check if D-1 is available
    d1_rev, d1_success = download_sales_report_for_date(d1_target, headers)
    eval_latest_date = d1_target if d1_success else (d1_target - timedelta(days=1))

    if not d1_success:
        logging.warning(f"App Store Sales Report not ready for {d1_target.strftime('%Y-%m-%d')}. Falling back to previous available day ({eval_latest_date.strftime('%Y-%m-%d')})...")

    # Cache daily downloads in memory
    daily_revenue_map = {}
    current_eval = eval_latest_date.replace(day=1)
    
    logging.info(f"Computing App Store MTD Revenue ({current_eval.strftime('%Y-%m-%d')} to {eval_latest_date.strftime('%Y-%m-%d')})...")
    
    while current_eval <= eval_latest_date:
        day_str = current_eval.strftime("%Y-%m-%d")
        
        # If we already downloaded the latest date above, reuse its value
        if current_eval == d1_target and d1_success:
            daily_revenue_map[day_str] = d1_rev
        else:
            day_rev, success = download_sales_report_for_date(current_eval, headers)
            if success:
                daily_revenue_map[day_str] = day_rev

        current_eval += timedelta(days=1)

    # Extract Latest (B21) and Previous (C21) from the map
    latest_str = eval_latest_date.strftime("%Y-%m-%d")
    previous_str = (eval_latest_date - timedelta(days=1)).strftime("%Y-%m-%d")

    b21_rev = daily_revenue_map.get(latest_str, 0.0)
    c21_rev = daily_revenue_map.get(previous_str, 0.0)
    d21_mtd = round(sum(daily_revenue_map.values()), 2)

    # Weekly check: If eval_latest_date was Sunday, sum Monday to Sunday
    is_week_done, w_start, w_end = get_completed_week_range(eval_latest_date)
    weekly_rev = None
    if is_week_done:
        logging.info(f"Completed week detected for App Store ({w_start} to {w_end})...")
        weekly_sum = 0.0
        cur = w_start
        while cur <= w_end:
            cur_str = cur.strftime("%Y-%m-%d")
            if cur_str in daily_revenue_map:
                weekly_sum += daily_revenue_map[cur_str]
            else:
                day_rev, success = download_sales_report_for_date(cur, headers)
                if success:
                    daily_revenue_map[cur_str] = day_rev
                    weekly_sum += day_rev
            cur += timedelta(days=1)
        weekly_rev = round(weekly_sum, 2)

    return b21_rev, c21_rev, d21_mtd, latest_str, weekly_rev


# -------------------------------------------------------------
# MASTER RUNNER PIPELINE
# -------------------------------------------------------------
def run_appstore_pipeline():
    logging.info(f"Extracting Live App Store Metrics for D-1 ({DISPLAY_DATE_STR})...")
    sheet = get_sheet_handle()

    # 1. Update Rating (B80)
    try:
        rating = fetch_app_store_rating()
        sheet.update(range_name=f'B{IOS_RATING_ROW}', values=[[rating]], value_input_option='USER_ENTERED')
        logging.info(f"Successfully populated Row {IOS_RATING_ROW} Rating ({rating})!")
    except Exception as e:
        logging.error(f"Failed to fetch App Store Rating: {e}")

    # 2. Update Revenue (B21:D21 or B21:E21)
    try:
        d1_rev, d2_rev, mtd_rev, latest_report_date, weekly_rev = fetch_ios_iap_revenue()
        
        if latest_report_date:
            logging.info(f"Latest App Store Sales Report Processed Date: {latest_report_date}")
            logging.info(f"App Store IAP Revenue -> D-1 (B21): INR {d1_rev}, D-2 (C21): INR {d2_rev}, MTD (D21): INR {mtd_rev}, Weekly (E21): {weekly_rev}")
        else:
            logging.warning("No App Store Sales Report date was available.")

        if weekly_rev is not None:
            sheet.update(
                range_name=f'B{IOS_REVENUE_ROW}:E{IOS_REVENUE_ROW}',
                values=[[d1_rev, d2_rev, mtd_rev, weekly_rev]],
                value_input_option='USER_ENTERED'
            )
            logging.info(f"Successfully populated Row {IOS_REVENUE_ROW} iOS Revenue including Weekly (B21={d1_rev}, C21={d2_rev}, D21={mtd_rev}, E21={weekly_rev})!")
        else:
            sheet.update(
                range_name=f'B{IOS_REVENUE_ROW}:D{IOS_REVENUE_ROW}',
                values=[[d1_rev, d2_rev, mtd_rev]],
                value_input_option='USER_ENTERED'
            )
            logging.info(f"Successfully populated Row {IOS_REVENUE_ROW} iOS Revenue (B21={d1_rev}, C21={d2_rev}, D21={mtd_rev})!")
    except Exception as e:
        logging.error(f"Failed to fetch iOS Revenue: {e}")


if __name__ == "__main__":
    run_appstore_pipeline()
