import os
import logging
import pymongo
from datetime import datetime, timedelta
import pytz
from dotenv import load_dotenv
from config import get_sheet_handle, YESTERDAY, DISPLAY_DATE_STR

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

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

INVALID_LOCATIONS = ["", None, "unknown", "Unknown", "NULL", "null", "N/A", "n/a", "-"]

def get_new_mandates_match(date_filter):
    """
    Matches the exact 'New Mandates Created' (Row 120) filter from cms_mongodb_runner.py.
    """
    return {
        "createdAt": date_filter,
        "status": "COMPLETED",
        "isDeleted": {"$ne": True},
        "$and": [
            {
                "$or": [
                    {"provider": "JUSPAY"},
                    {"merchantId": "M22M1CSQ63K77"},
                    {"provider": "GOOGLE_PLAY"},
                    {"provider": "APPLE"},
                ]
            },
            {
                "notificationPayload.request.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
                "event": {"$ne": "subscription.redemption.order.completed"},
                "providerPayload.payload.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
                "providerPayload.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
            },
        ],
    }

def fetch_country_wise(ottdb, date_filter):
    pipeline = [
        {"$match": get_new_mandates_match(date_filter)},
        {
            "$lookup": {
                "from": "users",
                "localField": "userId",
                "foreignField": "_id",
                "as": "user"
            }
        },
        {"$unwind": "$user"},
        {
            "$match": {
                "user.countryName": {"$nin": INVALID_LOCATIONS, "$exists": True}
            }
        },
        {
            "$group": {
                "_id": "$user.countryName",
                "transactionCount": {"$sum": 1}
            }
        },
        {"$sort": {"transactionCount": -1}},
        {"$limit": 5},
        {
            "$project": {
                "_id": 0,
                "country": "$_id",
                "transactionCount": 1
            }
        }
    ]
    return list(ottdb.wallettransactions.aggregate(pipeline))

def fetch_city_wise_abroad(ottdb, date_filter):
    pipeline = [
        {"$match": get_new_mandates_match(date_filter)},
        {
            "$lookup": {
                "from": "users",
                "localField": "userId",
                "foreignField": "_id",
                "as": "user"
            }
        },
        {"$unwind": "$user"},
        {
            "$match": {
                "user.countryName": {"$nin": ["India", "IN", "india"] + INVALID_LOCATIONS, "$exists": True},
                "user.cityName": {"$nin": INVALID_LOCATIONS, "$exists": True}
            }
        },
        {
            "$group": {
                "_id": {
                    "country": "$user.countryName",
                    "city": "$user.cityName"
                },
                "transactionCount": {"$sum": 1}
            }
        },
        {"$sort": {"transactionCount": -1}},
        {"$limit": 5},
        {
            "$project": {
                "_id": 0,
                "city": "$_id.city",
                "country": "$_id.country",
                "transactionCount": 1
            }
        }
    ]
    return list(ottdb.wallettransactions.aggregate(pipeline))

def fetch_city_wise_india(ottdb, date_filter):
    pipeline = [
        {"$match": get_new_mandates_match(date_filter)},
        {
            "$lookup": {
                "from": "users",
                "localField": "userId",
                "foreignField": "_id",
                "as": "user"
            }
        },
        {"$unwind": "$user"},
        {
            "$match": {
                "user.countryName": {"$in": ["India", "IN", "india"]},
                "user.cityName": {"$nin": INVALID_LOCATIONS, "$exists": True}
            }
        },
        {
            "$group": {
                "_id": "$user.cityName",
                "transactionCount": {"$sum": 1}
            }
        },
        {"$sort": {"transactionCount": -1}},
        {"$limit": 5},
        {
            "$project": {
                "_id": 0,
                "city": "$_id",
                "transactionCount": 1
            }
        }
    ]
    return list(ottdb.wallettransactions.aggregate(pipeline))

def run_citywise_pipeline():
    logging.info(f"Extracting Location Aggregations for D-1 ({DISPLAY_DATE_STR})...")
    
    mongo_uri = os.getenv("MONGO_URI")
    client = pymongo.MongoClient(mongo_uri)
    ottdb = client["ottdb"]
    
    date_filter = get_ist_d1_date_range()
    
    try:
        india_cities = fetch_city_wise_india(ottdb, date_filter)
        country_data = fetch_country_wise(ottdb, date_filter)
        abroad_cities = fetch_city_wise_abroad(ottdb, date_filter)
    finally:
        client.close()
        
    spreadsheet = get_sheet_handle().spreadsheet
    ws_city = spreadsheet.worksheet("citywise")
    
    india_rows = []
    for idx in range(5):
        if idx < len(india_cities):
            item = india_cities[idx]
            text = f"{item['city']}({item['transactionCount']})"
        else:
            text = "-"
        india_rows.append([idx + 1, text])
        
    ws_city.update(range_name="K3:L7", values=india_rows, value_input_option="USER_ENTERED")
    
    country_rows = []
    for idx in range(5):
        if idx < len(country_data):
            item = country_data[idx]
            text = f"{item['country']}({item['transactionCount']})"
        else:
            text = "-"
        country_rows.append([idx + 1, text])
        
    ws_city.update(range_name="K12:L16", values=country_rows, value_input_option="USER_ENTERED")
    
    abroad_rows = []
    for idx in range(5):
        if idx < len(abroad_cities):
            item = abroad_cities[idx]
            text = f"{item['city']}({item['transactionCount']})"
        else:
            text = "-"
        abroad_rows.append([idx + 1, text])
        
    ws_city.update(range_name="K21:L25", values=abroad_rows, value_input_option="USER_ENTERED")
    
    logging.info(f"Successfully populated all 3 location tables in 'citywise' tab for {DISPLAY_DATE_STR}!")

if __name__ == "__main__":
    run_citywise_pipeline()