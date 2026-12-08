import os
import time
import logging
from datetime import datetime, timedelta
import pytz
import gspread
from dotenv import load_dotenv

load_dotenv()

IST = pytz.timezone('Asia/Kolkata')
YESTERDAY = datetime.now(IST) - timedelta(days=1)
DISPLAY_DATE_STR = YESTERDAY.strftime('%d-%b-%Y')

SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "google_service_account.json")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID")
WORKSHEET_NAME = os.getenv("WORKSHEET_NAME", "01_Manual_Inputs_10th aug ").strip()

if not SPREADSHEET_ID:
    raise ValueError("SPREADSHEET_ID must be set in your .env file.")


def get_completed_week_range(eval_date=None):
    """
    Checks if a full Monday-Sunday week has just completed.
    
    If eval_date (D-1) is Sunday (weekday() == 6):
        - The complete 7-day week (Monday to Sunday) has ended.
        - Returns: (True, week_start_date, week_end_date)
    Otherwise:
        - Returns: (False, None, None)
    """
    if eval_date is None:
        eval_date = YESTERDAY.date() if isinstance(YESTERDAY, datetime) else YESTERDAY

    # Sunday is index 6 in Python datetime.weekday()
    if eval_date.weekday() == 6:
        week_end = eval_date                         # Sunday
        week_start = week_end - timedelta(days=6)    # Preceding Monday
        return True, week_start, week_end

    return False, None, None


def get_sheet_handle(max_retries=3, delay=5):
    """Initializes and returns the Google Sheet handle with flexible worksheet matching."""
    for attempt in range(1, max_retries + 1):
        try:
            gc = gspread.service_account(filename=SERVICE_ACCOUNT_FILE)
            sh = gc.open_by_key(SPREADSHEET_ID)
            
            # Flexible tab lookup (matches stripped sheet titles)
            worksheet = None
            for ws in sh.worksheets():
                if ws.title.strip() == WORKSHEET_NAME:
                    worksheet = ws
                    break
            
            if not worksheet:
                raise gspread.exceptions.WorksheetNotFound(WORKSHEET_NAME)

            # Update date in B2
            worksheet.update(range_name='B2', values=[[DISPLAY_DATE_STR]], value_input_option='USER_ENTERED')
            return worksheet

        except gspread.exceptions.WorksheetNotFound:
            raise gspread.exceptions.WorksheetNotFound(
                f"Worksheet matching '{WORKSHEET_NAME}' not found in spreadsheet. Available tabs: {[w.title for w in sh.worksheets()]}"
            )
        except gspread.exceptions.APIError as e:
            logging.warning(f"Google Sheets API error (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                raise
            time.sleep(delay)