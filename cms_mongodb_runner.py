import os
import logging
import pymongo
from datetime import datetime, timedelta
import pytz
from dotenv import load_dotenv
from config import get_sheet_handle, YESTERDAY, DISPLAY_DATE_STR, get_completed_week_range

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

def get_utc_date_range(start_date, end_date):
    """
    Generates exact IST midnight-to-midnight datetime filter converted to UTC for PyMongo.
    start_date: Included in range (00:00:00 IST)
    end_date: Excluded upper boundary (00:00:00 IST of end_date + 1 day)
    """
    ist = pytz.timezone('Asia/Kolkata')
    start_ist = ist.localize(datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0))
    next_day = end_date + timedelta(days=1)
    end_ist = ist.localize(datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0))
    
    start_utc = start_ist.astimezone(pytz.utc)
    end_utc = end_ist.astimezone(pytz.utc)
    
    return {"$gte": start_utc, "$lt": end_utc}

def fetch_metrics_for_range(ottdb, cms_db, date_filter, single_day_date_str=None):
    """Executes queries for a given date range filter in strict IST boundaries."""
    
    # -------------------------------------------------------------
    # A. USER ACQUISITION & REGISTRATIONS (ottdb.users)
    # -------------------------------------------------------------
    registrations = ottdb.users.count_documents({
        "createdAt": date_filter,
        "isDeleted": {"$ne": True}
    })

    # -------------------------------------------------------------
    # B. REVENUE, SUBSCRIPTIONS & RENEWALS (ottdb.wallettransactions)
    # -------------------------------------------------------------
    new_svod_pipeline = [
        {"$match": {"createdAt": date_filter}},
        {"$lookup": {"from": "wallettransactions", "localField": "_id", "foreignField": "userId", "as": "txns"}},
        {"$unwind": "$txns"},
        {
            "$match": {
                "txns.createdAt": date_filter,
                "txns.planType": "SUBSCRIPTION",
                "txns.status": {"$in": ["COMPLETED", "complete"]}
            }
        },
        {"$group": {"_id": "$_id"}},
        {"$count": "new_svod_unique_count"}
    ]
    new_svod_res = list(ottdb.users.aggregate(new_svod_pipeline))
    new_paid_subs = new_svod_res[0]["new_svod_unique_count"] if new_svod_res else 0

    # 1. Successful Renewals Filter (UNTOUCHED)
    renewals_successful_filter = {
        "updatedAt": date_filter,
        "event": "subscription.redemption.order.completed",
        "status": "COMPLETED",
        "isDeleted": {"$ne": True}
    }
    renewals_successful = ottdb.wallettransactions.count_documents(renewals_successful_filter)

    # 2. Total Renewal Revenue (Mapped directly to renewals_successful_filter)
    rev_pipeline = [
        {"$match": renewals_successful_filter},
        {
            "$group": {
                "_id": None,
                "total_revenue": {
                    "$sum": {
                        "$convert": {
                            "input": "$amount",
                            "to": "double",
                            "onError": 0.0,
                            "onNull": 0.0
                        }
                    }
                }
            }
        }
    ]
    rev_result = list(ottdb.wallettransactions.aggregate(rev_pipeline))
    total_renewal_revenue = round(float(rev_result[0]["total_revenue"]), 2) if rev_result else 0.0

    # 3. Failed Renewals
    failed_renewals = ottdb.wallettransactions.count_documents({
        "updatedAt": date_filter,
        "event": "subscription.redemption.order.failed",
        "status": "FAILED",
        "isDeleted": {"$ne": True}
    })

    all_payment_failures = ottdb.wallettransactions.count_documents({
        "createdAt": date_filter,
        "status": "FAILED",
        "isDeleted": {"$ne": True}
    })

    # -------------------------------------------------------------
    # C. CONTENT METRICS (CMS.content)
    # -------------------------------------------------------------
    if single_day_date_str:
        released_contents = list(cms_db.content.find(
            {
                "isPublished": True,
                "isDeleted": False,
                "releasingDate": single_day_date_str
            },
            {"_id": 1, "episodes": 1}
        ))
    else:
        start_month_str = datetime(YESTERDAY.year, YESTERDAY.month, 1).strftime("%Y-%m-%d")
        end_month_str = YESTERDAY.strftime("%Y-%m-%d")
        released_contents = list(cms_db.content.find(
            {
                "isPublished": True,
                "isDeleted": False,
                "releasingDate": {"$gte": start_month_str, "$lte": end_month_str}
            },
            {"_id": 1, "episodes": 1}
        ))

    episodes_released = sum(len(doc.get("episodes", {}).get("Hindi", [])) for doc in released_contents)

    target_date_str = single_day_date_str or YESTERDAY.strftime("%Y-%m-%d")
    live_series_docs = list(cms_db.content.find(
        {
            "isPublished": True,
            "isDeleted": False,
            "releasingDate": {"$lte": target_date_str}
        },
        {"_id": 1}
    ))
    total_series_live = len(live_series_docs)

    # -------------------------------------------------------------
    # D. APPLICATION HEALTH (ottdb.helpSupports)
    # -------------------------------------------------------------
    customer_tickets = ottdb.helpSupports.count_documents({
        "createdAt": date_filter,
        "isDeleted": {"$ne": True}
    })

    resolution_pipeline = [
        {
            "$match": {
                "createdAt": date_filter,
                "isDeleted": {"$ne": True},
                "statusMessage": {"$not": {"$size": 0}}
            }
        },
        {
            "$project": {
                "resolution_time_hours": {
                    "$divide": [
                        {"$subtract": [{"$arrayElemAt": ["$statusMessage.createdAt", 0]}, "$createdAt"]},
                        3600000
                    ]
                }
            }
        },
        {
            "$group": {
                "_id": None,
                "avg_resolution_time": {"$avg": "$resolution_time_hours"}
            }
        }
    ]

    res_time = list(ottdb.helpSupports.aggregate(resolution_pipeline))
    avg_ticket_resolution_hours = round(float(res_time[0]["avg_resolution_time"]), 2) if res_time else 0.0

    # -------------------------------------------------------------
    # E. CHURN TELEMETRY & MANDATES (ottdb.wallettransactions) - UNTOUCHED
    # -------------------------------------------------------------
    daily_churn = ottdb.wallettransactions.count_documents({
        "createdAt": date_filter,
        "state": {"$in": ["REVOKED", "PAUSED"]}
    })
    voluntary_churn = ottdb.wallettransactions.count_documents({
        "createdAt": date_filter,
        "state": "REVOKED",
        "details": "USER_CANCELLED"
    })
    failed_payment_churn = ottdb.wallettransactions.count_documents({
        "createdAt": date_filter,
        "status": "FAILED"
    })

    # Base query for new mandates: Juspay, PhonePe (M22M1CSQ63K77), Google Play, or Apple
    new_mandates_filter = {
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
            # Exclude recurring renewal debits / redemptions
            {
                "notificationPayload.request.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
                "event": {"$ne": "subscription.redemption.order.completed"},
                "providerPayload.payload.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
                "providerPayload.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
            },
        ],
    }

    # Row 120: New Mandates Created
    new_mandates_created = ottdb.wallettransactions.count_documents(new_mandates_filter)

    # Row 119: Total Active Mandates
    active_mandates_filter = {
        **new_mandates_filter,
        "state": {"$in": ["COMPLETED", "complete", "ACTIVE"]}
    }
    total_active_mandates = ottdb.wallettransactions.count_documents(active_mandates_filter)

    mandates_revoked = ottdb.wallettransactions.count_documents({
        "createdAt": date_filter,
        "state": {"$in": ["REVOKED", "PAUSED"]},
        "isDeleted": {"$ne": True}
    })

    # -------------------------------------------------------------
    # F. PHONEPE GATEWAY FAILURES & TELEMETRY - UNTOUCHED
    # -------------------------------------------------------------
    phonepe_base = {
        "createdAt": date_filter,
        "isDeleted": {"$ne": True},
        "$or": [
            {"status": {"$in": ["FAILED", "failed"]}},
            {"state": {"$in": ["FAILED", "failed"]}}
        ],
        "$and": [
            {
                "$or": [
                    {"provider": "PHONEPE"},
                    {"merchantId": "M22M1CSQ63K77"},
                    {"merchantId": "ROCKETRONLINE"},
                    {
                        "provider": "JUSPAY",
                        "gateway": "PHONEPE"
                    }
                ]
            }
        ]
    }

    phonepe_intent_failures = len(ottdb.wallettransactions.distinct(
        "userId",
        {
            **phonepe_base,
            "$or": [
                {"details": {"$in": ["TXN_NOT_COMPLETED"]}},
                {"providerPayload.payload.detailedErrorCode": "INTENT_EXPIRED"},
                {"providerPayload.detailedErrorCode": "INTENT_EXPIRED"}
            ]
        }
    ))

    phonepe_low_balance = len(ottdb.wallettransactions.distinct(
        "userId",
        {**phonepe_base, "details": "INSUFFICIENT_BALANCE"}
    ))

    phonepe_blocked = len(ottdb.wallettransactions.distinct(
        "userId",
        {
            **phonepe_base,
            "$or": [
                {"details": {"$in": ["TXN_BLOCKED"]}},
                {"providerPayload.errorCode": {"$in": ["TXN_BLOCKED"]}},
                {"providerPayload.payload.errorCode": {"$in": ["TXN_BLOCKED"]}}
            ]
        }
    ))

    phonepe_tech_issues = len(ottdb.wallettransactions.distinct(
        "userId",
        {
            **phonepe_base,
            "details": {"$nin": ["TXN_NOT_COMPLETED", "INSUFFICIENT_BALANCE", "TXN_BLOCKED"]},
            "providerPayload.errorCode": {"$nin": ["TXN_NOT_COMPLETED", "INSUFFICIENT_BALANCE", "TXN_BLOCKED"]},
            "providerPayload.payload.errorCode": {"$nin": ["TXN_NOT_COMPLETED", "INSUFFICIENT_BALANCE", "TXN_BLOCKED"]},
            "providerPayload.detailedErrorCode": {"$ne": "INTENT_EXPIRED"},
            "providerPayload.payload.detailedErrorCode": {"$ne": "INTENT_EXPIRED"}
        }
    ))

    # -------------------------------------------------------------
    # G. MANDATE SETUP REVENUE ONLY (Excludes Renewals / Redemptions)
    # -------------------------------------------------------------
    non_redemption_conditions = {
        "notificationPayload.request.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
        "event": {"$ne": "subscription.redemption.order.completed"},
        "providerPayload.payload.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
        "providerPayload.paymentFlow.type": {"$ne": "SUBSCRIPTION_REDEMPTION"},
    }

    def sum_setup_revenue(entity_or_conditions):
        pipeline = [
            {
                "$match": {
                    "createdAt": date_filter,
                    "status": {"$in": ["COMPLETED", "complete"]},
                    "isDeleted": {"$ne": True},
                    "$and": [
                        {"$or": entity_or_conditions},
                        non_redemption_conditions,
                    ],
                }
            },
            {
                "$group": {
                    "_id": None,
                    "totalAmount": {
                        "$sum": {
                            "$convert": {
                                "input": "$amount",
                                "to": "double",
                                "onError": 0.0,
                                "onNull": 0.0,
                            }
                        }
                    },
                }
            },
        ]
        res = list(ottdb.wallettransactions.aggregate(pipeline))
        return round(float(res[0]["totalAmount"]), 2) if res else 0.0

    # Row 19: PhonePe Mandate Setup Revenue ONLY (Renewals removed)
    phonepe_revenue = sum_setup_revenue([
        {"provider": "PHONEPE"},
        {"merchantId": {"$in": ["M22M1CSQ63K77", "ROCKETRONLINE"]}},
        {"provider": "JUSPAY", "gateway": "PHONEPE"},
    ])

    # Row 20: Google Play Mandate Setup Revenue ONLY
    gplay_revenue = sum_setup_revenue([
        {"provider": "GOOGLE_PLAY"},
    ])

    # Row 21: Apple Mandate Setup Revenue ONLY
    apple_revenue = sum_setup_revenue([
        {"provider": "APPLE"},
    ])

    # Row 22: SETU Mandate Setup Revenue ONLY
    setu_revenue = sum_setup_revenue([
        {"provider": "JUSPAY", "gateway": "SETU"},
    ])

    return {
        "registrations": registrations,
        "new_paid_subs": new_paid_subs,
        "renewals_successful": renewals_successful,
        "total_renewal_revenue": total_renewal_revenue,
        "failed_renewals": failed_renewals,
        "all_payment_failures": all_payment_failures,
        "episodes_released": episodes_released,
        "total_series_live": total_series_live,
        "customer_tickets": customer_tickets,
        "avg_ticket_resolution_hours": avg_ticket_resolution_hours,
        "daily_churn": daily_churn,
        "voluntary_churn": voluntary_churn,
        "failed_payment_churn": failed_payment_churn,
        "total_active_mandates": total_active_mandates,
        "new_mandates_created": new_mandates_created,
        "phonepe_revenue": phonepe_revenue,
        "gplay_revenue": gplay_revenue,
        "apple_revenue": apple_revenue,
        "setu_revenue": setu_revenue,
        "mandates_revoked": mandates_revoked,
        "phonepe_intent_failures": phonepe_intent_failures,
        "phonepe_low_balance": phonepe_low_balance,
        "phonepe_blocked": phonepe_blocked,
        "phonepe_tech_issues": phonepe_tech_issues
    }

def run_cms_mongodb_pipeline():
    logging.info("Starting MongoDB CMS Metrics Extraction...")

    mongo_uri = os.getenv("MONGO_URI")
    client = pymongo.MongoClient(mongo_uri)
    
    ottdb = client["ottdb"]
    cms_db = client["CMS"]

    # IST Date Definitions
    d1_date = YESTERDAY.date() if isinstance(YESTERDAY, datetime) else YESTERDAY
    d2_date = d1_date - timedelta(days=1)
    mtd_start_date = datetime(d1_date.year, d1_date.month, 1).date()

    # Exact IST date filters
    d1_filter = get_utc_date_range(d1_date, d1_date)
    d2_filter = get_utc_date_range(d2_date, d2_date)
    mtd_filter = get_utc_date_range(mtd_start_date, d1_date)

    # Check weekly trigger
    is_week_done, w_start, w_end = get_completed_week_range(d1_date)
    weekly_metrics = None
    if is_week_done:
        logging.info(f"Completed Week Detected: {w_start} to {w_end}. Calculating Weekly metrics...")
        weekly_filter = get_utc_date_range(w_start, w_end)
        weekly_metrics = fetch_metrics_for_range(ottdb, cms_db, weekly_filter)

    try:
        d1_metrics = fetch_metrics_for_range(ottdb, cms_db, d1_filter, d1_date.strftime("%Y-%m-%d"))
        d2_metrics = fetch_metrics_for_range(ottdb, cms_db, d2_filter, d2_date.strftime("%Y-%m-%d"))
        mtd_metrics = fetch_metrics_for_range(ottdb, cms_db, mtd_filter)

        active_subscribers_eod = ottdb.users.count_documents({
            "isSubscriber": True,
            "isDeleted": {"$ne": True}
        })

    finally:
        client.close()

    # -------------------------------------------------------------
    # WRITE METRICS TO GOOGLE SHEET
    # Column B: Today (D-1)
    # Column C: Yesterday (D-2)
    # Column D: MTD
    # Column E: Weekly (When Sunday ends / Week completes)
    # -------------------------------------------------------------
    sheet = get_sheet_handle()

    def update_row(row, d1_val, d2_val, mtd_val, weekly_val=None):
        if is_week_done and weekly_val is not None:
            sheet.update(
                range_name=f'B{row}:E{row}',
                values=[[d1_val, d2_val, mtd_val, weekly_val]],
                value_input_option='USER_ENTERED'
            )
        else:
            sheet.update(
                range_name=f'B{row}:D{row}',
                values=[[d1_val, d2_val, mtd_val]],
                value_input_option='USER_ENTERED'
            )

    w = weekly_metrics or {}

    # User Acquisition
    update_row(11, d1_metrics["registrations"], d2_metrics["registrations"], mtd_metrics["registrations"], w.get("registrations"))

    # Revenue & Subscriptions (Mandate Setup Revenue Only)
    # Row 19: Subscription Revenue – PhonePe (INR)
    update_row(19, d1_metrics["phonepe_revenue"], d2_metrics["phonepe_revenue"], mtd_metrics["phonepe_revenue"], w.get("phonepe_revenue"))
    
    # Row 20: IAP Revenue – Google Play (INR)
    update_row(20, d1_metrics["gplay_revenue"], d2_metrics["gplay_revenue"], mtd_metrics["gplay_revenue"], w.get("gplay_revenue"))

    # Row 21: IAP Revenue – Apple (INR)
    update_row(21, d1_metrics["apple_revenue"], d2_metrics["apple_revenue"], mtd_metrics["apple_revenue"], w.get("apple_revenue"))

    # Row 22: IAP Revenue – SETU (INR)
    update_row(22, d1_metrics["setu_revenue"], d2_metrics["setu_revenue"], mtd_metrics["setu_revenue"], w.get("setu_revenue"))
    
    update_row(30, d1_metrics["new_paid_subs"], d2_metrics["new_paid_subs"], mtd_metrics["new_paid_subs"], w.get("new_paid_subs"))
    
    # Row 32: Successful Renewals
    update_row(32, d1_metrics["renewals_successful"], d2_metrics["renewals_successful"], mtd_metrics["renewals_successful"], w.get("renewals_successful"))
    
    # Row 33: Total Renewal Revenue (Untouched - captures all completed renewals across gateways)
    update_row(33, d1_metrics["total_renewal_revenue"], d2_metrics["total_renewal_revenue"], mtd_metrics["total_renewal_revenue"], w.get("total_renewal_revenue"))
    
    # Row 34: Failed Renewals
    update_row(34, d1_metrics["failed_renewals"], d2_metrics["failed_renewals"], mtd_metrics["failed_renewals"], w.get("failed_renewals"))
    
    update_row(35, d1_metrics["all_payment_failures"], d2_metrics["all_payment_failures"], mtd_metrics["all_payment_failures"], w.get("all_payment_failures"))

    # Active Subscribers EOD
    update_row(36, active_subscribers_eod, active_subscribers_eod, active_subscribers_eod, active_subscribers_eod if is_week_done else None)

    # Content Metrics
    update_row(56, d1_metrics["episodes_released"], d2_metrics["episodes_released"], mtd_metrics["episodes_released"], w.get("episodes_released"))
    update_row(57, d1_metrics["total_series_live"], d2_metrics["total_series_live"], mtd_metrics["total_series_live"], d1_metrics["total_series_live"] if is_week_done else None)

    # Application Health
    update_row(81, d1_metrics["customer_tickets"], d2_metrics["customer_tickets"], mtd_metrics["customer_tickets"], w.get("customer_tickets"))
    update_row(82, d1_metrics["avg_ticket_resolution_hours"], d2_metrics["avg_ticket_resolution_hours"], mtd_metrics["avg_ticket_resolution_hours"], w.get("avg_ticket_resolution_hours"))

    # Churn Telemetry
    update_row(71, d1_metrics["daily_churn"], d2_metrics["daily_churn"], mtd_metrics["daily_churn"], w.get("daily_churn"))
    update_row(72, d1_metrics["voluntary_churn"], d2_metrics["voluntary_churn"], mtd_metrics["voluntary_churn"], w.get("voluntary_churn"))
    update_row(73, d1_metrics["failed_payment_churn"], d2_metrics["failed_payment_churn"], mtd_metrics["failed_payment_churn"], w.get("failed_payment_churn"))

    # Mandates
    update_row(119, d1_metrics["total_active_mandates"], d2_metrics["total_active_mandates"], mtd_metrics["total_active_mandates"], w.get("total_active_mandates"))
    update_row(120, d1_metrics["new_mandates_created"], d2_metrics["new_mandates_created"], mtd_metrics["new_mandates_created"], w.get("new_mandates_created"))
    update_row(121, d1_metrics["mandates_revoked"], d2_metrics["mandates_revoked"], mtd_metrics["mandates_revoked"], w.get("mandates_revoked"))

    # PhonePe Failures
    update_row(125, d1_metrics["phonepe_intent_failures"], d2_metrics["phonepe_intent_failures"], mtd_metrics["phonepe_intent_failures"], w.get("phonepe_intent_failures"))
    update_row(126, d1_metrics["phonepe_low_balance"], d2_metrics["phonepe_low_balance"], mtd_metrics["phonepe_low_balance"], w.get("phonepe_low_balance"))
    update_row(127, d1_metrics["phonepe_blocked"], d2_metrics["phonepe_blocked"], mtd_metrics["phonepe_blocked"], w.get("phonepe_blocked"))
    update_row(128, d1_metrics["phonepe_tech_issues"], d2_metrics["phonepe_tech_issues"], mtd_metrics["phonepe_tech_issues"], w.get("phonepe_tech_issues"))

    logging.info(f"Successfully populated Today (D-1), Yesterday (D-2), MTD, and Weekly metrics into tab '{sheet.title}'!")

if __name__ == "__main__":
    run_cms_mongodb_pipeline()