import os
import logging
import pymongo
from bson import ObjectId
from datetime import datetime, timedelta
import pytz
from dotenv import load_dotenv
from config import get_sheet_handle, YESTERDAY, DISPLAY_DATE_STR

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

PLAN_399_IDS = [
    ObjectId("689e0045a8379b7e434a2e9e"),
    ObjectId("689d7bbfa8379b7e434a2dfb")
]

PLAN_899_IDS = [
    ObjectId("687f6bf9143ba56abb4930ec"),
    ObjectId("687f41f7575b9e48ec80060c")
]

ALL_PLAN_IDS = PLAN_399_IDS + PLAN_899_IDS

def get_ist_d1_date_range():
    """Generates exact IST midnight-to-midnight UTC bounds for D-1."""
    ist = pytz.timezone('Asia/Kolkata')
    d1_date = YESTERDAY.date() if isinstance(YESTERDAY, datetime) else YESTERDAY
    start_ist = ist.localize(datetime(d1_date.year, d1_date.month, d1_date.day, 0, 0, 0))
    end_ist = start_ist + timedelta(days=1)
    
    return {
        "$gte": start_ist.astimezone(pytz.utc),
        "$lt": end_ist.astimezone(pytz.utc)
    }

def fetch_exact_plan_metrics(ottdb, date_filter):
    pipeline = [
        {
            "$match": {
                "subscriptionId": {"$in": ALL_PLAN_IDS},
                "createdAt": date_filter
            }
        },
        {
            "$project": {
                "subscriptionId": 1,
                "status": 1,
                "state": 1,
                "is_ios": {
                    "$cond": [
                        {
                            "$or": [
                                {"$eq": ["$provider", "APPLE"]},
                                {"$eq": ["$deviceType", "ios"]},
                                {"$eq": ["$providerPayload.deviceType", "ios"]}
                            ]
                        },
                        True,
                        False
                    ]
                }
            }
        },
        {
            "$group": {
                "_id": {
                    "subscriptionId": "$subscriptionId",
                    "is_ios": "$is_ios"
                },
                "subscribed": {
                    "$sum": {
                        "$cond": [
                            {"$eq": ["$status", "COMPLETED"]},
                            1,
                            0
                        ]
                    }
                },
                "revoked": {
                    "$sum": {
                        "$cond": [
                            {
                                "$and": [
                                    {"$eq": ["$status", "COMPLETED"]},
                                    {"$eq": ["$state", "REVOKED"]}
                                ]
                            },
                            1,
                            0
                        ]
                    }
                }
            }
        }
    ]

    results = list(ottdb.wallettransactions.aggregate(pipeline))

    metrics = {
        "sub_399_android": 0, "rev_399_android": 0,
        "sub_399_ios": 0,     "rev_399_ios": 0,
        "sub_899_android": 0, "rev_899_android": 0,
        "sub_899_ios": 0,     "rev_899_ios": 0,
    }

    for doc in results:
        sub_id = doc["_id"]["subscriptionId"]
        is_ios = doc["_id"]["is_ios"]
        sub_cnt = doc.get("subscribed", 0)
        rev_cnt = doc.get("revoked", 0)

        if sub_id in PLAN_399_IDS:
            if is_ios:
                metrics["sub_399_ios"] += sub_cnt
                metrics["rev_399_ios"] += rev_cnt
            else:
                metrics["sub_399_android"] += sub_cnt
                metrics["rev_399_android"] += rev_cnt
        elif sub_id in PLAN_899_IDS:
            if is_ios:
                metrics["sub_899_ios"] += sub_cnt
                metrics["rev_899_ios"] += rev_cnt
            else:
                metrics["sub_899_android"] += sub_cnt
                metrics["rev_899_android"] += rev_cnt

    return metrics

def append_daily_plan_metrics():
    logging.info(f"Extracting Plan 399 & 899 Metrics for D-1 ({DISPLAY_DATE_STR})...")
    
    mongo_uri = os.getenv("MONGO_URI")
    client = pymongo.MongoClient(mongo_uri)
    ottdb = client["ottdb"]
    
    date_filter = get_ist_d1_date_range()
    
    try:
        m = fetch_exact_plan_metrics(ottdb, date_filter)
    finally:
        client.close()
        
    spreadsheet = get_sheet_handle().spreadsheet
    ws_plan = spreadsheet.worksheet("plan 399 and 899")
    
    existing_dates = ws_plan.col_values(1)
    if DISPLAY_DATE_STR in existing_dates:
        logging.warning(f"Date {DISPLAY_DATE_STR} already exists in 'plan 399 and 899'! Skipping duplicate append.")
        return

    next_row = max(len(existing_dates) + 1, 2)

    row_values = [
        DISPLAY_DATE_STR,                       # Col A: Date
        m["sub_399_android"],                   # Col B: Subscribed 399 Android
        m["sub_399_ios"],                       # Col C: Subscribed 399 ios
        f"=B{next_row}+C{next_row}",            # Col D: Total Subscribed 399
        m["rev_399_android"],                   # Col E: Revoked android 399
        m["rev_399_ios"],                       # Col F: Revoked ios 399
        f"=E{next_row}+F{next_row}",            # Col G: Total Revoked 399
        m["sub_899_android"],                   # Col H: Subscribed 899 Android
        m["sub_899_ios"],                       # Col I: Subscribed 899 ios
        f"=H{next_row}+I{next_row}",            # Col J: Total Subscribed 899
        m["rev_899_android"],                   # Col K: Revoked android 899
        m["rev_899_ios"],                       # Col L: Revoked ios 899
        f"=K{next_row}+L{next_row}"             # Col M: Total Revoked 899
    ]

    ws_plan.update(
        range_name=f'A{next_row}:M{next_row}',
        values=[row_values],
        value_input_option='USER_ENTERED'
    )
    
    logging.info(f"Successfully appended D-1 ({DISPLAY_DATE_STR}) plan metrics at Row {next_row} in 'plan 399 and 899'!")

if __name__ == "__main__":
    append_daily_plan_metrics()
