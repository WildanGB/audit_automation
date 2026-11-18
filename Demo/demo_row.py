import os
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()
supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])

# Insert a fake audit mismatch row
supabase.table("audit_exceptions").insert({
    "client_name": "Acme Trading WLL",
    "ledger_row": 104,
    "invoice_number": "INV-2026-88",
    "ledger_amount": 1500.00,
    "invoice_amount": 1450.00
}).execute()

# Query it back
response = supabase.table("audit_exceptions").select("*").execute()
print(response.data)