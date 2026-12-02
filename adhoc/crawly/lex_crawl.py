# crawl_lex.py

import random
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx
from bs4 import BeautifulSoup

DB_PATH = "lex_crawl.db"
USER_AGENT = "LexScraper/1.0 (contact: your-email@example.com)"

MAX_WORKERS = 12           # concurrency
REQUESTS_PER_SECOND = 1.5  # global rate
MAX_RETRIES = 3

session = httpx.Session()
session.headers.update({"User-Agent": USER_AGENT})

# --- Rate limiter (global across threads) ---

class RateLimiter:
    def __init__(self, rate_per_sec, capacity=5):
        self.capacity = capacity
        self.tokens = capacity
        self.rate = rate_per_sec
        self.lock = threading.Lock()
        self.timestamp = time.monotonic()

    def acquire(self):
        while True:
            with self.lock:
                now = time.monotonic()
                elapsed = now - self.timestamp
                # Refill tokens
                self.tokens = min(
                    self.capacity,
                    self.tokens + elapsed * self.rate
                )
                self.timestamp = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
            # Sleep a bit before trying again
            time.sleep(0.01)

rate_limiter = RateLimiter(REQUESTS_PER_SECOND)

# --- DB helpers ---

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS urls (
            url TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'pending',
            http_status INTEGER,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pages (
            url TEXT PRIMARY KEY,
            title TEXT,
            content TEXT,
            fetched_at REAL
        )
    """)
    conn.commit()
    conn.close()

def insert_urls(urls):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    for u in urls:
        try:
            cur.execute(
                "INSERT OR IGNORE INTO urls (url) VALUES (?)",
                (u,)
            )
        except sqlite3.Error:
            pass
    conn.commit()
    conn.close()

def get_pending_batch(limit=1000):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        SELECT url, attempts
        FROM urls
        WHERE status = 'pending'
          AND attempts < ?
        LIMIT ?
    """, (MAX_RETRIES, limit))
    rows = cur.fetchall()
    conn.close()
    return rows

def save_page(url, http_status, title, content, error=None):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    now = time.time()

    status = 'done' if http_status and http_status < 400 and not error else 'failed'

    cur.execute("""
        UPDATE urls
        SET status = ?, http_status = ?, attempts = attempts + 1, last_error = ?
        WHERE url = ?
    """, (status, http_status, (str(error) if error else None), url))

    if status == 'done':
        cur.execute("""
            INSERT OR REPLACE INTO pages (url, title, content, fetched_at)
            VALUES (?, ?, ?, ?)
        """, (url, title, content, now))

    conn.commit()
    conn.close()

# --- Fetch + parse ---

def fetch_and_parse(url, attempts_so_far):
    # Simple jitter so threads don't synchronize
    time.sleep(random.uniform(0.05, 0.2))

    rate_limiter.acquire()

    try:
        resp = session.get(url, timeout=15)
        status = resp.status_code
        if status >= 500:
            # Treat as transient
            raise httpx.RequestError(f"Server error {status}")

        html = resp.text
        # Example parse: extract title and main content very roughly
        soup = BeautifulSoup(html, "lxml")

        # This part you should customize per the lex.dk HTML structure
        title_tag = soup.find("h1") or soup.find("title")
        title = title_tag.get_text(strip=True) if title_tag else None

        # Example: main article body by CSS class or similar
        main = soup.find("article") or soup.find("div", {"class": "main-content"})
        content = main.get_text("\n", strip=True) if main else soup.get_text("\n", strip=True)

        save_page(url, status, title, content, error=None)
        return url, None

    except Exception as e:  # noqa: BLE001
        # Save as failed (or let retry logic handle “pending” status, but here we mark failed on each attempt)
        save_page(url, None, None, None, error=e)
        return url, e

def crawl_once(batch_size=1000):
    rows = get_pending_batch(limit=batch_size)
    if not rows:
        return 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(fetch_and_parse, url, attempts): url
            for (url, attempts) in rows
        }
        for fut in as_completed(futures):
            url = futures[fut]
            _, err = fut.result()
            if err:
                print(f"[FAIL] {url}: {err}")
            else:
                print(f"[OK]   {url}")

    return len(rows)

def main():
    init_db()
    # 1) Run a separate script once to populate URLs from sitemap into DB via insert_urls()
    # 2) Then run this main() repeatedly (or in a loop) to consume all pending URLs

    while True:
        processed = crawl_once(batch_size=800)
        if processed == 0:
            print("No more pending URLs.")
            break
        print(f"Processed batch of {processed} URLs.")

if __name__ == "__main__":
    main()
