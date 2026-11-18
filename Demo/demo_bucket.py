import os
from dotenv import load_dotenv
from supabase import create_client

load_dotenv()
supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])

bucket_name = "audit-invoices"
local_pdf_path = "Wildan_Abbasi_CV.pdf"    # dummy audit invoice
remote_path = "acme_trading/inv_088.pdf"   # Virtual folder path inside the bucket

# Upload PDF to private bucket
with open(local_pdf_path, "rb") as f:
    supabase.storage.from_(bucket_name).upload(
        path=remote_path,
        file=f,
        file_options={"content-type": "application/pdf", "upsert": "true"}
    )
print("Uploaded:", remote_path)

#Download PDF bytes back into Python (ready to pass to Gemini API)
pdf_bytes = supabase.storage.from_(bucket_name).download(remote_path)
print("Downloaded bytes:", len(pdf_bytes))

# Generate a temporary 60-second link for a human auditor to view in Streamlit
signed_url = supabase.storage.from_(bucket_name).create_signed_url(remote_path, 60)
print("Temporary viewer link:", signed_url["signedURL"])