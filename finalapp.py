import streamlit as st
import sqlite3
import pandas as pd
import smtplib
import time
import uuid
import requests
import imaplib
import email
from datetime import date, datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

DB = "cold_email.db"
DAILY_LIMIT = 30

# ================= PAGE CONFIG =================
st.set_page_config(
    page_title="Cold Email System",
    page_icon="📧",
    layout="wide"
)

# ================= STATE =================
if "running" not in st.session_state:
    st.session_state.running = False
if "tg_token" not in st.session_state:
    st.session_state.tg_token = ""
if "tg_chat" not in st.session_state:
    st.session_state.tg_chat = ""

# ================= DB =================
def db():
    return sqlite3.connect(DB, check_same_thread=False)

def init_db():
    conn = db()
    cur = conn.cursor()

    cur.execute("""CREATE TABLE IF NOT EXISTS campaigns(
        name TEXT PRIMARY KEY,
        created_date TEXT DEFAULT CURRENT_TIMESTAMP
    )""")

    cur.execute("""CREATE TABLE IF NOT EXISTS leads(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT NOT NULL,
        icebreaker TEXT,
        campaign TEXT NOT NULL,
        tracking_id TEXT UNIQUE,
        replied INTEGER DEFAULT 0,
        step INTEGER DEFAULT 0,
        created_date TEXT DEFAULT CURRENT_TIMESTAMP,
        last_sent TEXT
    )""")

    cur.execute("""CREATE TABLE IF NOT EXISTS inboxes(
        email TEXT PRIMARY KEY,
        password TEXT NOT NULL,
        added_date TEXT DEFAULT CURRENT_TIMESTAMP
    )""")

    cur.execute("""CREATE TABLE IF NOT EXISTS templates(
        step INTEGER PRIMARY KEY,
        subject TEXT NOT NULL,
        body TEXT NOT NULL,
        updated_date TEXT DEFAULT CURRENT_TIMESTAMP
    )""")

    cur.execute("""CREATE TABLE IF NOT EXISTS campaign_inboxes(
        campaign TEXT NOT NULL,
        email TEXT NOT NULL,
        PRIMARY KEY(campaign, email)
    )""")

    cur.execute("""CREATE TABLE IF NOT EXISTS send_log(
        email TEXT NOT NULL,
        date TEXT NOT NULL,
        count INTEGER DEFAULT 0,
        PRIMARY KEY(email, date)
    )""")

    cur.execute("""CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY,
        value TEXT
    )""")

    conn.commit()
    conn.close()

init_db()

# ================= SETTINGS =================
def save_setting(key, value):
    conn = db()
    conn.execute("REPLACE INTO settings VALUES (?, ?)", (key, value))
    conn.commit()
    conn.close()

def get_setting(key):
    conn = db()
    result = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return result[0] if result else ""

# ================= TELEGRAM =================
def notify(msg):
    try:
        token = st.session_state.get("tg_token", "") or get_setting("tg_token")
        chat = st.session_state.get("tg_chat", "") or get_setting("tg_chat")

        if not token or not chat:
            return False

        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": msg},
            timeout=5
        )
        return response.status_code == 200
    except:
        return False

# ================= DAILY LIMIT CHECK =================
def can_send_today(inbox_email):
    conn = db()
    today = str(date.today())
    
    result = conn.execute(
        "SELECT count FROM send_log WHERE email=? AND date=?",
        (inbox_email, today)
    ).fetchone()
    conn.close()
    
    count = result[0] if result else 0
    return count < DAILY_LIMIT

def increment_send_count(inbox_email):
    conn = db()
    today = str(date.today())
    
    conn.execute("""
        INSERT INTO send_log (email, date, count) VALUES (?, ?, 1)
        ON CONFLICT(email, date) DO UPDATE SET count=count+1
    """, (inbox_email, today))
    conn.commit()
    conn.close()

def get_send_count(inbox_email):
    conn = db()
    today = str(date.today())
    
    result = conn.execute(
        "SELECT count FROM send_log WHERE email=? AND date=?",
        (inbox_email, today)
    ).fetchone()
    conn.close()
    
    return result[0] if result else 0

# ================= SAFE CSV HANDLER =================
def clean_csv(df):
    try:
        df.columns = df.columns.str.lower().str.strip()

        required = ["name", "email", "icebreaker"]
        missing = [c for c in required if c not in df.columns]

        if missing:
            st.error(f"Missing columns: {', '.join(missing)}")
            return None

        df = df[required].copy()
        df = df.dropna(subset=["email"])
        df = df.drop_duplicates(subset=["email"])
        df = df[df["email"].str.contains("@", na=False)]

        if len(df) == 0:
            st.error("No valid data found")
            return None

        return df

    except Exception as e:
        st.error(f"CSV Error: {e}")
        return None

# ================= EMAIL SENDING =================
def send_email(acc, lead, subject, body):
    try:
        body = body.replace("{name}", str(lead.get("name", "")).strip())
        body = body.replace("{icebreaker}", str(lead.get("icebreaker", "")).strip())
        body += f"\n\nref:{lead.get('tracking_id', '')}"

        msg = MIMEMultipart()
        msg["Subject"] = subject
        msg["From"] = acc["email"]
        msg["To"] = lead["email"]
        msg.attach(MIMEText(body, "plain"))

        server = smtplib.SMTP("smtp-mail.outlook.com", 587, timeout=30)
        server.starttls()
        server.login(acc["email"], acc["password"])
        server.send_message(msg)
        server.quit()

        return True

    except:
        return False

# ================= REPLY DETECTION =================
def check_replies():
    try:
        conn = db()
        cur = conn.cursor()

        inboxes = cur.execute("SELECT email, password FROM inboxes").fetchall()
        
        keywords = ["thanks", "thank you", "interested", "yes", "sure", "later"]

        for inbox_email, inbox_password in inboxes:
            try:
                mail = imaplib.IMAP4_SSL("imap-mail.outlook.com", timeout=10)
                mail.login(inbox_email, inbox_password)
                mail.select("INBOX")

                _, msgs = mail.search(None, "UNSEEN")

                if not msgs[0]:
                    mail.logout()
                    continue

                for msg_id in msgs[0].split():
                    try:
                        _, data = mail.fetch(msg_id, "RFC822")
                        msg = email.message_from_bytes(data[0][1])

                        sender = str(msg.get("From", "")).lower()
                        subject = str(msg.get("Subject", "")).lower()
                        
                        body = ""
                        if msg.is_multipart():
                            for part in msg.walk():
                                if part.get_content_type() == "text/plain":
                                    try:
                                        body += part.get_payload(decode=True).decode(errors="ignore")
                                    except:
                                        pass
                        else:
                            try:
                                body = msg.get_payload(decode=True).decode(errors="ignore")
                            except:
                                pass

                        full_text = (subject + " " + body).lower()

                        leads = cur.execute(
                            "SELECT id, email, tracking_id FROM leads WHERE replied=0"
                        ).fetchall()

                        for lead_id, lead_email, tracking_id in leads:
                            email_match = lead_email.lower() in sender
                            tracking_match = tracking_id in full_text if tracking_id else False
                            reply_match = "re:" in subject and any(k in full_text for k in keywords)

                            if email_match or tracking_match or reply_match:
                                cur.execute("UPDATE leads SET replied=1 WHERE id=?", (lead_id,))
                                notify(f"Reply from {lead_email}")

                    except:
                        continue

                mail.logout()

            except:
                continue

        conn.commit()
        conn.close()

    except:
        pass

# ================= RUN ENGINE =================
def run_campaign(campaign, step):
    if st.session_state.running:
        st.warning("Campaign already running")
        return

    st.session_state.running = True

    try:
        st.info(f"Starting campaign: {campaign}")
        check_replies()

        conn = db()
        cur = conn.cursor()

        inboxes = cur.execute("SELECT email, password FROM inboxes").fetchall()

        template = cur.execute(
            "SELECT subject, body FROM templates WHERE step=?",
            (step,)
        ).fetchone()

        leads = cur.execute("""
            SELECT id, name, email, icebreaker, campaign, tracking_id, step
            FROM leads
            WHERE campaign=? AND replied=0 AND step=?
        """, (campaign, step)).fetchall()

        conn.close()

        if not inboxes:
            st.error("No inboxes configured")
            return

        if not template:
            st.error("No template for this step")
            return

        if not leads:
            st.info("No leads to send")
            return

        inbox_index = 0
        sent, failed, skipped = 0, 0, 0
        progress_bar = st.progress(0)

        for idx, lead in enumerate(leads):
            lead_data = {
                "id": lead[0],
                "name": lead[1],
                "email": lead[2],
                "icebreaker": lead[3],
                "campaign": lead[4],
                "tracking_id": lead[5],
                "step": lead[6]
            }

            inbox_email, inbox_password = inboxes[inbox_index]

            if not can_send_today(inbox_email):
                skipped += 1
                inbox_index = (inbox_index + 1) % len(inboxes)
                continue

            if send_email(
                {"email": inbox_email, "password": inbox_password},
                lead_data,
                template[0],
                template[1]
            ):
                sent += 1
                increment_send_count(inbox_email)
                
                conn = db()
                conn.execute(
                    "UPDATE leads SET step=step+1, last_sent=? WHERE id=?",
                    (datetime.now().isoformat(), lead_data["id"])
                )
                conn.commit()
                conn.close()

                st.write(f"✓ Sent to {lead_data['email']}")
            else:
                failed += 1
                st.write(f"✗ Failed {lead_data['email']}")

            inbox_index = (inbox_index + 1) % len(inboxes)
            time.sleep(2)
            
            progress_bar.progress((idx + 1) / len(leads))

        summary = f"Sent: {sent} | Failed: {failed} | Skipped: {skipped}"
        st.success(summary)
        notify(summary)

    except Exception as e:
        st.error(f"Error: {e}")
    finally:
        st.session_state.running = False

# ================= UI =================
st.title("Cold Email System")

menu = st.sidebar.radio("Menu", [
    "Dashboard",
    "Campaigns",
    "Inbox",
    "Upload Leads",
    "Templates",
    "Run Campaign",
    "Telegram"
])

# ================= DASHBOARD =================
if menu == "Dashboard":
    st.subheader("Overview")
    
    conn = db()
    total_leads = pd.read_sql("SELECT COUNT(*) as count FROM leads", conn)["count"][0]
    total_replies = pd.read_sql("SELECT COUNT(*) as count FROM leads WHERE replied=1", conn)["count"][0]
    total_campaigns = pd.read_sql("SELECT COUNT(*) as count FROM campaigns", conn)["count"][0]
    conn.close()
    
    col1, col2, col3 = st.columns(3)
    col1.metric("Total Leads", total_leads)
    col2.metric("Replies", total_replies)
    col3.metric("Campaigns", total_campaigns)
    
    st.subheader("Recent Leads")
    conn = db()
    df = pd.read_sql("""
        SELECT name, email, campaign, replied 
        FROM leads 
        ORDER BY created_date DESC LIMIT 10
    """, conn)
    conn.close()
    st.dataframe(df, use_container_width=True)

# ================= CAMPAIGNS =================
elif menu == "Campaigns":
    st.subheader("Create Campaign")
    
    name = st.text_input("Campaign Name")
    
    if st.button("Create"):
        if name.strip():
            conn = db()
            try:
                conn.execute("INSERT INTO campaigns VALUES (?, ?)", (name, datetime.now().isoformat()))
                conn.commit()
                st.success(f"Campaign '{name}' created")
            except:
                st.error(f"Campaign already exists")
            finally:
                conn.close()
    
    st.subheader("All Campaigns")
    conn = db()
    campaigns = pd.read_sql("SELECT name FROM campaigns", conn)
    conn.close()
    
    if len(campaigns) > 0:
        st.dataframe(campaigns, use_container_width=True)
    else:
        st.info("No campaigns yet")

# ================= INBOX =================
elif menu == "Inbox":
    st.subheader("Add Email Account")
    
    email_addr = st.text_input("Email Address")
    password = st.text_input("App Password", type="password")
    
    if st.button("Add Email"):
        if email_addr and password:
            if "@" in email_addr:
                conn = db()
                try:
                    conn.execute("INSERT OR REPLACE INTO inboxes VALUES (?, ?, ?)", 
                                (email_addr, password, datetime.now().isoformat()))
                    conn.commit()
                    st.success(f"Email '{email_addr}' added")
                except:
                    st.error(f"Error adding email")
                finally:
                    conn.close()
            else:
                st.error("Invalid email")
        else:
            st.error("Fill all fields")
    
    st.subheader("Configured Emails")
    conn = db()
    inboxes = pd.read_sql("SELECT email FROM inboxes", conn)
    conn.close()
    
    if len(inboxes) > 0:
        st.dataframe(inboxes, use_container_width=True)
    else:
        st.info("No emails added")

# ================= UPLOAD LEADS =================
elif menu == "Upload Leads":
    st.subheader("Import Leads")
    
    conn = db()
    campaigns = pd.read_sql("SELECT name FROM campaigns", conn)
    conn.close()

    if len(campaigns) == 0:
        st.warning("Create a campaign first")
    else:
        campaign = st.selectbox("Select Campaign", campaigns["name"].tolist())
        
        uploaded_file = st.file_uploader("Upload CSV", type=["csv"])

        if uploaded_file:
            df = pd.read_csv(uploaded_file)
            df = clean_csv(df)

            if df is not None:
                st.write(f"Preview - {len(df)} leads")
                st.dataframe(df, use_container_width=True)

                if st.button("Import Leads"):
                    conn = db()
                    try:
                        for _, row in df.iterrows():
                            conn.execute("""
                                INSERT INTO leads(name, email, icebreaker, campaign, tracking_id, created_date)
                                VALUES (?, ?, ?, ?, ?, ?)
                            """, (
                                row["name"].strip(),
                                row["email"].strip(),
                                row["icebreaker"].strip(),
                                campaign,
                                str(uuid.uuid4()),
                                datetime.now().isoformat()
                            ))
                        
                        conn.commit()
                        st.success(f"{len(df)} leads imported")
                    except Exception as e:
                        st.error(f"Import failed: {e}")
                    finally:
                        conn.close()

# ================= TEMPLATES =================
elif menu == "Templates":
    st.subheader("Email Templates")
    
    step = st.selectbox("Step", [0, 1, 2, 3])
    subject = st.text_input("Subject")
    body = st.text_area("Body", height=200)

    if st.button("Save Template"):
        if subject and body:
            conn = db()
            try:
                conn.execute("REPLACE INTO templates VALUES (?, ?, ?, ?)", 
                            (step, subject, body, datetime.now().isoformat()))
                conn.commit()
                st.success(f"Template Step {step} saved")
            except:
                st.error("Error saving")
            finally:
                conn.close()
        else:
            st.error("Fill all fields")
    
    st.subheader("All Templates")
    conn = db()
    templates = pd.read_sql("SELECT step, subject FROM templates ORDER BY step", conn)
    conn.close()
    
    if len(templates) > 0:
        st.dataframe(templates, use_container_width=True)

# ================= RUN CAMPAIGN =================
elif menu == "Run Campaign":
    st.subheader("Launch Campaign")
    
    conn = db()
    campaigns = pd.read_sql("SELECT name FROM campaigns", conn)
    conn.close()

    if len(campaigns) == 0:
        st.warning("No campaigns")
    else:
        campaign = st.selectbox("Campaign", campaigns["name"].tolist())
        step = st.selectbox("Step", [0, 1, 2, 3])

        if st.button("START CAMPAIGN"):
            run_campaign(campaign, step)

# ================= TELEGRAM =================
elif menu == "Telegram":
    st.subheader("Telegram Notifications")
    
    token = st.text_input("Bot Token", type="password")
    chat = st.text_input("Chat ID")

    if st.button("Save"):
        if token and chat:
            st.session_state.tg_token = token
            st.session_state.tg_chat = chat
            save_setting("tg_token", token)
            save_setting("tg_chat", chat)
            st.success("Telegram saved")
        else:
            st.error("Fill all fields")
