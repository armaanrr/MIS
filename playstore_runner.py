import os
import csv
import io
import logging
import zipfile
from datetime import datetime, timedelta
from google_play_scraper import app
from google.oauth2 import service_account
from google.cloud import storage
from dotenv import load_dotenv
from config import get_sheet_handle, YESTERDAY, DISPLAY_DATE_STR, get_completed_week_range

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

PACKAGE_NAME = os.getenv("ANDROID_PACKAGE_NAME", "com.rheaanddia.rocketreels")
SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "google_service_account.json")
GCS_BUCKET_ID = os.getenv("PLAYSTORE_GCS_BUCKET_ID", "pubsite_prod_7910803270475571681")

if not PACKAGE_NAME or not SERVICE_ACCOUNT_FILE:
    raise ValueError("ANDROID_PACKAGE_NAME and GOOGLE_APPLICATION_CREDENTIALS must be set in .env")

# Standard FX Conversion Rates to INR
FX_RATES_TO_INR = {
    "INR": 1.0,
    "USD": 84.0,
    "AED": 22.8,
    "AUD": 55.5,
    "BDT": 0.70,
    "CAD": 61.2,
    "EUR": 91.5,
    "GBP": 109.5,
    "IDR": 0.0054,
    "LKR": 0.28,
    "MYR": 19.5,
    "NZD": 50.8,
    "PKR": 0.30,
    "PLN": 21.2,
    "QAR": 23.0,
    "SAR": 22.4,
    "SGD": 63.8,
    "THB": 2.45,
    "VND": 0.0033
}

# -------------------------------------------------------------
# 1. PLAY STORE OVERALL RATING
# -------------------------------------------------------------
def fetch_overall_play_store_rating():
    result = app(PACKAGE_NAME, lang='en', country='in')
    score = result.get('score')
    if score is None:
        raise KeyError(f"Could not retrieve 'score' from Play Store metadata for {PACKAGE_NAME}")
    rating = round(float(score), 2)
    logging.info(f"Source of Truth Scraped Rating (India Store): {rating}")
    return rating

# -------------------------------------------------------------
# 2. DYNAMIC MULTI-CURRENCY IAP REVENUE (TODAY D-1, YESTERDAY D-2, MTD, WEEKLY)
# -------------------------------------------------------------
def fetch_dynamic_revenue_from_gcs():
    """
    Parses GCS sales reports, calculates multi-currency INR revenue,
    and returns (d1_revenue, d2_revenue, mtd_revenue, weekly_revenue).
    """
    if not GCS_BUCKET_ID:
        raise ValueError("PLAYSTORE_GCS_BUCKET_ID must be configured in .env")

    credentials = service_account.Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE)
    storage_client = storage.Client(credentials=credentials, project=credentials.project_id)
    bucket = storage_client.bucket(GCS_BUCKET_ID)
    
    all_blobs = list(bucket.list_blobs(prefix="sales/salesreport_"))
    if not all_blobs:
        raise RuntimeError(f"No financial CSV reports found in GCS bucket '{GCS_BUCKET_ID}'")

    sorted_blobs = sorted(all_blobs, key=lambda x: x.name, reverse=True)

    for blob in sorted_blobs:
        logging.info(f"Processing sales report from GCS: {blob.name}")
        raw_bytes = blob.download_as_bytes()
        
        if blob.name.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as z:
                csv_filename = [name for name in z.namelist() if name.endswith(".csv")][0]
                with z.open(csv_filename) as f:
                    csv_text = f.read().decode("utf-8")
        else:
            csv_text = raw_bytes.decode("utf-8")
        
        reader = list(csv.DictReader(io.StringIO(csv_text)))
        if not reader:
            continue

        all_dates = []
        for row in reader:
            date_str = row.get("Transaction Date") or row.get("Order Charged Date") or ""
            if date_str:
                all_dates.append(date_str)

        if not all_dates:
            continue

        latest_date_str = sorted(all_dates)[-1]
        latest_date_obj = datetime.strptime(latest_date_str, "%Y-%m-%d").date()
        
        yesterday_date = YESTERDAY.date() if isinstance(YESTERDAY, datetime) else YESTERDAY

        target_d1_obj = min(yesterday_date, latest_date_obj)
        d1_str = target_d1_obj.strftime("%Y-%m-%d")
        d2_str = (target_d1_obj - timedelta(days=1)).strftime("%Y-%m-%d")
        month_start_str = target_d1_obj.replace(day=1).strftime("%Y-%m-%d")

        # Check weekly completion
        is_week_done, w_start, w_end = get_completed_week_range(target_d1_obj)
        w_start_str = w_start.strftime("%Y-%m-%d") if is_week_done else None
        w_end_str = w_end.strftime("%Y-%m-%d") if is_week_done else None

        d1_revenue = 0.0
        d2_revenue = 0.0
        mtd_revenue = 0.0
        weekly_revenue = 0.0

        for row in reader:
            pkg = row.get("Package Name") or row.get("package_name") or ""
            if pkg == PACKAGE_NAME or not pkg:
                row_date = row.get("Transaction Date") or row.get("Order Charged Date") or ""
                if not row_date:
                    continue

                curr = (row.get("Currency of Sale") or row.get("Currency of sale") or "INR").strip().upper()
                fx_multiplier = FX_RATES_TO_INR.get(curr, 1.0)

                raw_amount = row.get("Item Price") or row.get("Charged Amount") or row.get("Merchant Currency Charged Amount") or "0"
                try:
                    amount = float(raw_amount)
                except ValueError:
                    amount = 0.0

                inr_val = amount * fx_multiplier

                # 1. D-1 (Today - B20)
                if row_date == d1_str:
                    d1_revenue += inr_val

                # 2. D-2 (Yesterday - C20)
                if row_date == d2_str:
                    d2_revenue += inr_val

                # 3. MTD (Month to Date - D20)
                if month_start_str <= row_date <= d1_str:
                    mtd_revenue += inr_val

                # 4. Weekly (Monday to Sunday - E20)
                if is_week_done and (w_start_str <= row_date <= w_end_str):
                    weekly_revenue += inr_val

        d1_revenue = round(d1_revenue, 2)
        d2_revenue = round(d2_revenue, 2)
        mtd_revenue = round(mtd_revenue, 2)
        weekly_revenue = round(weekly_revenue, 2) if is_week_done else None

        logging.info(f"Revenue Evaluated ({d1_str}) -> Today (B20): INR {d1_revenue}, Yesterday (C20): INR {d2_revenue}, MTD (D20): INR {mtd_revenue}, Weekly (E20): {weekly_revenue}")
        return d1_revenue, d2_revenue, mtd_revenue, weekly_revenue

    logging.warning("No sales records found in GCS. Returning 0.0 for all.")
    return 0.0, 0.0, 0.0, None

# -------------------------------------------------------------
# MASTER UPDATE RUNNER
# -------------------------------------------------------------
def update_play_store_metrics():
    logging.info(f"Extracting Live Play Store Metrics for D-1 ({DISPLAY_DATE_STR})...")
    sheet = get_sheet_handle()

    # 1. Play Store Rating (B79)
    try:
        play_store_rating = fetch_overall_play_store_rating()
        sheet.update(range_name='B79', values=[[play_store_rating]], value_input_option='USER_ENTERED')
        logging.info(f"Successfully populated B79 (Rating: {play_store_rating}) for {DISPLAY_DATE_STR}!")
    except Exception as e:
        logging.error(f"Failed to fetch/update Play Store Rating: {e}")

    # 2. IAP Revenue (B20:D20 or B20:E20)
    try:
        d1_rev, d2_rev, mtd_rev, weekly_rev = fetch_dynamic_revenue_from_gcs()
        if weekly_rev is not None:
            sheet.update(
                range_name='B20:E20',
                values=[[d1_rev, d2_rev, mtd_rev, weekly_rev]],
                value_input_option='USER_ENTERED'
            )
            logging.info(f"Successfully populated Row 20 Revenue with Weekly (B20={d1_rev}, C20={d2_rev}, D20={mtd_rev}, E20={weekly_rev})!")
        else:
            sheet.update(
                range_name='B20:D20',
                values=[[d1_rev, d2_rev, mtd_rev]],
                value_input_option='USER_ENTERED'
            )
            logging.info(f"Successfully populated Row 20 Revenue (B20={d1_rev}, C20={d2_rev}, D20={mtd_rev})!")
    except Exception as e:
        logging.error(f"Failed to fetch/update IAP Revenue from GCS: {e}")

if __name__ == "__main__":
    update_play_store_metrics()
