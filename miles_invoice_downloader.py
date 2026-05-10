import os
import re
import base64
import time
from pathlib import Path
from datetime import datetime
from email.utils import parsedate_to_datetime
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from playwright.sync_api import sync_playwright

SENDER_FILTER    = "MILES Mobility"
YEAR_FILTER      = "2026"
DOWNLOAD_DIR     = Path("miles_invoices")
CREDENTIALS_FILE = "credentials.json"
TOKEN_FILE       = "token.json"
SCOPES           = ["https://www.googleapis.com/auth/gmail.readonly"]

MONTH_NAMES = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December"
}

def get_gmail_service():
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDENTIALS_FILE):
                raise FileNotFoundError("credentials.json not found")
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)

def search_emails(service):
    query = (
        f'from:"{SENDER_FILTER}" subject:"invoice" '
        f'after:{YEAR_FILTER}/01/01 '
        f'before:{int(YEAR_FILTER) + 1}/01/01'
    )
    print(f"\nSearching: {query}")
    messages, page_token = [], None
    while True:
        params = {"userId": "me", "q": query, "maxResults": 100}
        if page_token:
            params["pageToken"] = page_token
        resp = service.users().messages().list(**params).execute()
        messages.extend(resp.get("messages", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    print(f"Found {len(messages)} emails")
    return messages

def get_email_details(service, msg_id):
    msg = service.users().messages().get(userId="me", id=msg_id, format="full").execute()
    subject, date_str = "", ""
    for h in msg["payload"].get("headers", []):
        if h["name"] == "Subject":
            subject = h["value"]
        if h["name"] == "Date":
            date_str = h["value"]
    try:
        date = parsedate_to_datetime(date_str)
    except Exception:
        date = datetime.now()
    plain_text = extract_plain_text(msg["payload"])
    html = extract_html(msg["payload"])
    links = extract_invoice_link(plain_text, html)
    invoice_nr = extract_invoice_number(plain_text)
    return subject, date, links, invoice_nr

def extract_plain_text(payload):
    if payload.get("mimeType") == "text/plain":
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="ignore")
    for part in payload.get("parts", []):
        result = extract_plain_text(part)
        if result:
            return result
    return ""

def extract_html(payload):
    if payload.get("mimeType") == "text/html":
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="ignore")
    for part in payload.get("parts", []):
        result = extract_html(part)
        if result:
            return result
    return ""

def extract_invoice_link(plain_text, html):
    if plain_text:
        all_links = re.findall(r'\(\s*(https?://clicks\.miles-mobility\.com/[^\s\)]+)\s*\)', plain_text)
        if all_links:
            return [all_links[0]]
    if html:
        html_links = re.findall(r'href=["\']([^"\']*clicks\.miles-mobility\.com[^"\']+)["\']', html)
        if html_links:
            return [html_links[0]]
    if plain_text:
        all_miles = re.findall(r'(https?://[^\s\)]+miles-mobility\.com[^\s\)]+)', plain_text)
        if all_miles:
            return [all_miles[0]]
    return []

def extract_invoice_number(plain_text):
    if plain_text:
        match = re.search(r'Invoice\s+nr\.?:?\s*(\d+)', plain_text, re.IGNORECASE)
        if match:
            return match.group(1)
    return None

def download_invoice(url, save_path):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(accept_downloads=True)
        page = context.new_page()
        try:
            print(f"    Opening page...")
            with page.expect_download(timeout=30000) as dl_info:
                try:
                    page.goto(url, timeout=30000, wait_until="domcontentloaded")
                except Exception as e:
                    if "Download is starting" in str(e) or "download" in str(e).lower():
                        print(f"    Direct download starting...")
                    else:
                        raise
                try:
                    selectors = [
                        "a:has-text('Download Invoice')",
                        "a:has-text('Download invoice')",
                        "a:has-text('Download')",
                        "button:has-text('Download')",
                        "a[href*='.pdf']",
                        "a[download]",
                    ]
                    for sel in selectors:
                        el = page.query_selector(sel)
                        if el:
                            print(f"    Clicking: {sel}")
                            el.click()
                            break
                except Exception:
                    pass
            download = dl_info.value
            download.save_as(save_path)
            browser.close()
            return True
        except Exception as e:
            print(f"    Error: {e}")
            try:
                browser.close()
            except Exception:
                pass
            return False

def month_folder(base_dir, date):
    name = f"{date.year}-{date.month:02d}_{MONTH_NAMES[date.month]}"
    folder = base_dir / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder

def safe_name(text):
    return re.sub(r'[<>:"/\\|?*\n\r]', '_', text).strip()[:50]

def main():
    print("=" * 60)
    print("  MILES Mobility Invoice Downloader 2026")
    print("=" * 60)
    service = get_gmail_service()
    messages = search_emails(service)
    if not messages:
        print("No emails found.")
        return
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    success, fail, skip = 0, 0, 0
    for i, msg in enumerate(messages, 1):
        print(f"\n-- Email {i}/{len(messages)} --")
        subject, date, links, invoice_nr = get_email_details(service, msg["id"])
        print(f"  Date: {date.strftime('%d/%m/%Y')}  |  Subject: {subject}")
        if invoice_nr:
            print(f"  Invoice nr: {invoice_nr}")
        if not links:
            print("  No link found - skipping")
            skip += 1
            continue
        folder = month_folder(DOWNLOAD_DIR, date)
        if invoice_nr:
            filename = f"{date.strftime('%Y-%m-%d')}_invoice_{invoice_nr}.pdf"
        else:
            filename = f"{date.strftime('%Y-%m-%d')}_{safe_name(subject)}.pdf"
        save_path = folder / filename
        if save_path.exists():
            print(f"  Already exists: {filename}")
            skip += 1
            continue
        print(f"  Downloading...")
        if download_invoice(links[0], save_path):
            print(f"  Saved: {folder.name}/{filename}")
            success += 1
        else:
            fail += 1
        time.sleep(1)
    print("\n" + "=" * 60)
    print(f"  Downloaded: {success}")
    print(f"  Skipped:    {skip}")
    print(f"  Failed:     {fail}")
    print(f"\nFiles saved in: {DOWNLOAD_DIR.resolve()}")
    print("\nFolder structure:")
    for folder in sorted(DOWNLOAD_DIR.iterdir()):
        if folder.is_dir():
            files = list(folder.glob("*.pdf"))
            print(f"   {folder.name}/  ({len(files)} files)")

if __name__ == "__main__":
    main()
