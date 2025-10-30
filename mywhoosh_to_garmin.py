#!/usr/bin/env python3
import os, re, json, hashlib, time, pathlib, logging
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
import requests

# ---- Config via env vars ----
MYWHOOSH_ACTIVITIES_URL = os.getenv("MYWHOOSH_ACTIVITIES_URL", "https://event.mywhoosh.com/user/activities")
# Paste your exact browser Cookie header value into MYWHOOSH_COOKIE (store as a GitHub Secret).
MYWHOOSH_COOKIE = os.getenv("MYWHOOSH_COOKIE", "")
DOWNLOAD_DIR = pathlib.Path(os.getenv("DOWNLOAD_DIR", "./downloads")).resolve()
STATE_DIR = pathlib.Path(os.getenv("STATE_DIR", "./.state")).resolve()
STATE_FILE = STATE_DIR / "uploaded.json"

GARTH_PROFILE = os.getenv("GARTH_PROFILE", str((STATE_DIR / "garth_session").resolve()))
GARMIN_EMAIL = os.getenv("GARMIN_EMAIL")
GARMIN_PASSWORD = os.getenv("GARMIN_PASSWORD")

# Optional filters
MAX_NEW_FILES = int(os.getenv("MAX_NEW_FILES", "10"))  # safety limit per run
MIN_BYTES = int(os.getenv("MIN_BYTES", "5000"))        # ignore obviously empty/corrupt downloads

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(levelname)s: %(message)s")

def load_state():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"uploaded_hashes": {}, "uploaded_names": {}}

def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))

def sha1_file(p: pathlib.Path) -> str:
    h = hashlib.sha1()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()

def fetch_mywhoosh_page() -> str:
    if not MYWHOOSH_COOKIE:
        raise SystemExit("Missing MYWHOOSH_COOKIE env var.")
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
        "Cookie": MYWHOOSH_COOKIE,
    }
    r = requests.get(MYWHOOSH_ACTIVITIES_URL, headers=headers, timeout=30)
    r.raise_for_status()
    return r.text

FIT_LINK_RE = re.compile(r'href=["\']([^"\']+\.fit(?:\?[^"\']*)?)["\']', re.IGNORECASE)

def extract_fit_links(html: str, base: str):
    # naive but effective: grab any .fit URLs in the page (covers direct anchors & scripted links)
    links = set()
    for m in FIT_LINK_RE.finditer(html):
        url = m.group(1)
        if not url.lower().startswith(("http://", "https://")):
            url = urljoin(base, url)
        links.add(url)
    return sorted(links)

def safe_filename(url: str) -> str:
    name = os.path.basename(urlparse(url).path) or "activity.fit"
    # tack on timestamp to avoid collisions on identical names
    return f"{int(time.time())}_{name}"

def download_fit(url: str, cookie: str) -> pathlib.Path | None:
    headers = {"User-Agent": "Mozilla/5.0", "Cookie": cookie, "Accept": "*/*"}
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    local = DOWNLOAD_DIR / safe_filename(url)
    with requests.get(url, headers=headers, timeout=60, stream=True) as r:
        if r.status_code == 403:
            logging.warning("403 for %s (cookie likely expired).", url)
            return None
        r.raise_for_status()
        with local.open("wb") as f:
            for chunk in r.iter_content(1 << 14):
                if chunk:
                    f.write(chunk)
    if local.stat().st_size < MIN_BYTES:
        logging.warning("Downloaded file too small (%d bytes): %s", local.stat().st_size, local)
        local.unlink(missing_ok=True)
        return None
    return local

def ensure_garth_logged_in():
    # Lazy import so users without garth installed still get a helpful error.
    try:
        import garth
    except ImportError:
        raise SystemExit("Missing dependency: pip install garth")
    os.environ["GARTH_HOME"] = GARTH_PROFILE  # where tokens are persisted
    pathlib.Path(GARTH_PROFILE).parent.mkdir(parents=True, exist_ok=True)

    # If a prior session exists, garth auto-loads it; else do a fresh login
    try:
        garth.load(GARTH_PROFILE)
        return garth
    except Exception:
        pass

    if not (GARMIN_EMAIL and GARMIN_PASSWORD):
        raise SystemExit("Missing GARMIN_EMAIL/GARMIN_PASSWORD env vars for first-time login.")
    garth.login(GARMIN_EMAIL, GARMIN_PASSWORD)  # will prompt for MFA in first interactive run if enabled
    garth.save(GARTH_PROFILE)
    return garth

def upload_to_garmin(fit_path: pathlib.Path) -> bool:
    garth = ensure_garth_logged_in()
    with fit_path.open("rb") as f:
        try:
            uploaded = garth.client.upload(f)  # returns JSON with activityId on success
            logging.info("Uploaded %s -> %s", fit_path.name, uploaded)
            return True
        except Exception as e:
            msg = str(e)
            # Common duplicate indicator from backend; treat as success to avoid re-uploading
            if "duplicate" in msg.lower() or "already exists" in msg.lower() or "409" in msg:
                logging.info("Duplicate on Garmin, skipping: %s", fit_path.name)
                return True
            logging.error("Upload failed for %s: %s", fit_path.name, msg)
            return False

def main():
    state = load_state()

    html = fetch_mywhoosh_page()
    fit_urls = extract_fit_links(html, MYWHOOSH_ACTIVITIES_URL)
    if not fit_urls:
        logging.warning("No .FIT links found on the page. Is the cookie still valid?")
        return

    logging.info("Found %d .FIT links on page.", len(fit_urls))

    new_files = []
    for url in fit_urls:
        if len(new_files) >= MAX_NEW_FILES:
            break
        # Avoid refetching obvious repeats by name fragment
        name_key = os.path.basename(urlparse(url).path).lower()
        if name_key in state["uploaded_names"]:
            continue
        p = download_fit(url, MYWHOOSH_COOKIE)
        if p:
            new_files.append(p)

    if not new_files:
        logging.info("Nothing new to upload.")
        return

    uploaded_count = 0
    for p in new_files:
        file_hash = sha1_file(p)
        if file_hash in state["uploaded_hashes"]:
            logging.info("Already uploaded by hash, skipping %s", p.name)
            continue
        if upload_to_garmin(p):
            state["uploaded_hashes"][file_hash] = {
                "name": p.name,
                "ts": datetime.now(timezone.utc).isoformat()
            }
            state["uploaded_names"][re.sub(r"^\d+_", "", p.name).lower()] = True
            uploaded_count += 1
            save_state(state)

    logging.info("Done. Uploaded %d/%d new file(s).", uploaded_count, len(new_files))

if __name__ == "__main__":
    main()
