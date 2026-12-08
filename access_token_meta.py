import os, requests
from dotenv import load_dotenv
load_dotenv()

t = os.getenv("META_ACCESS_TOKEN", "").strip()
ver = os.getenv("META_GRAPH_API_VERSION")
base = os.getenv("META_GRAPH_BASE_URL")
print("VERSION repr:", repr(ver))
print("BASE repr:   ", repr(base))
print("URL from env:", f"{base}/{ver}/me/adaccounts")

fields = {"access_token": t, "fields": "id,name,account_id"}

print("\n[A] hardcoded URL:")
r = requests.get("https://graph.facebook.com/v20.0/me/adaccounts", params=fields)
print(r.status_code, r.text[:600])

print("\n[B] URL built from .env:")
r = requests.get(f"{base}/{ver}/me/adaccounts", params=fields)
print(r.status_code, r.text[:600])