#!/usr/bin/env python3
"""
Steelo dev server — serves static files + handles admin save + order endpoints.
Run: python3 server.py
"""
from http.server import HTTPServer, SimpleHTTPRequestHandler
from html import escape as html_escape
import json, os, re, hashlib, time, smtplib, threading
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import meta_capi
import analytics

# Railway injects PORT; fall back to 8891 for local dev
PORT     = int(os.environ.get('PORT', 8891))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_JS  = os.path.join(BASE_DIR, 'js', 'data.js')

# ── Admin auth ────────────────────────────────────────────────────────────────
# Set ADMIN_PASSWORD env var before deploying. Default is for local dev only.
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'steelo-admin')
# The token is the SHA-256 hash of the password. Stateless — no session store needed.
ADMIN_TOKEN = hashlib.sha256(ADMIN_PASSWORD.encode()).hexdigest()

# ── Rate limiting (payment endpoint) ─────────────────────────────────────────
_rate: dict = {}          # ip → [timestamp, ...]
RATE_WINDOW  = 60         # seconds
RATE_LIMIT   = 5          # max attempts per window
ANALYTICS_LIMIT = 120     # funnel beacons per window — a real session sends a
                          # handful; this only sheds a flood
META_EVENT_LIMIT = 60     # Pixel-event reports per window
# Events whose CAPI twin this public endpoint may send. Strictly an allow-list:
# Purchase and InitiateCheckout are sent from the payment path instead, where the
# order is known to be real, so a browser cannot conjure a conversion.
# InitiateCheckout is here so its CAPI copy goes out at the same instant as the
# Pixel call. It used to be sent from /payment/init, which only fires for people
# who reach the payment step — so every abandoned checkout was a browser event
# with no server twin, which is the coverage gap Meta reported.
META_SERVER_TWIN = {'AddToCart', 'InitiateCheckout'}
# Names the ledger will record at all. /meta/event is public, and without this
# anyone could fill the diagnostics table with noise — which matters, because
# that table is what we use to judge whether deduplication is working.
META_KNOWN_EVENTS = {'PageView', 'ViewContent', 'AddToCart',
                     'InitiateCheckout', 'AddPaymentInfo', 'Purchase'}
COUPON_LIMIT = 15         # coupon tries per window — enough for honest typos,
                          # not enough to enumerate codes
# Largest POST body each endpoint will read. Until the image upload there was no
# cap at all: the server would read whatever Content-Length claimed, and it is a
# single-threaded HTTPServer, so one client declaring a gigabyte could hold up
# the whole site. The general limit is generous — the biggest real payload is
# /admin/save at roughly 10 KB — and only the upload needs room for a 2 MB image
# carried as base64.
MAX_BODY        = 256 * 1024
MAX_BODY_UPLOAD = 4 * 1024 * 1024
LEAD_LIMIT   = 6          # lead beacons per window. Its own bucket, so a flood
                          # of them cannot use up the payment allowance and lock
                          # a real customer out of checking out.

# ── Google Sheets config ──────────────────────────────────────────────────────
# 1. Create a Google Sheet, share it with the service account email (Editor).
# 2. Paste the Sheet ID from the URL below (the long string between /d/ and /edit).
# 3. Save your service account credentials JSON as credentials.json in this folder.
SHEET_ID        = os.environ.get('STEELO_SHEET_ID', '1DsV1E82jfN_X-QXnSrFPerhOY_xCRQ08ezG85m6BGnc')
CREDENTIALS_FILE = os.path.join(BASE_DIR, 'credentials.json')

SHEET_COLUMNS = [
    'Order ID', 'Date', 'Name', 'Email', 'Phone',
    'Address', 'Apartment', 'City', 'Postal Code', 'Country',
    'Notes', 'Items', 'Total (₪)', 'Status',
    'Floor', 'Delivery', 'Delivery Fee (₪)',
    'Coupon', 'Coupon Discount (₪)',
    # Tranzila's own reference: the confirmation code on an approval, the
    # Response code on a decline. Appended at the end on purpose — Status is
    # addressed as column N by row number, and inserting anywhere earlier would
    # move it. Without this there was no way to hold a row up against Tranzila's
    # report and say whether the money actually arrived.
    'Payment Ref',
]

# Column letters addressed directly by the row updates below.
ORDER_COL_STATUS      = 'N'
ORDER_COL_PAYMENT_REF = 'T'

# The statuses a row can hold, and what each one means:
#   Pending Payment — reached the card form; nothing has come back yet
#   Paid            — Tranzila approved it (Response 000)
#   Payment Failed  — Tranzila declined it, or the customer cancelled
#   New             — saved from a path that never had a payment result
#   TEST            — the hidden test product
ORDER_STATUS_PENDING = 'Pending Payment'
ORDER_STATUS_PAID    = 'Paid'
ORDER_STATUS_FAILED  = 'Payment Failed'

# Marketing-list tab header (one row per customer who reaches payment).
MARKETING_COLUMNS = [
    'Date', 'Name', 'Email', 'Phone', 'Email Opt-in', 'WhatsApp Opt-in', 'Order ID',
]

# Leads tab header — one row per person who completed the details step, whether
# or not they ever paid. This is the abandoned-cart list: `marketing` above only
# ever sees people who reached the payment screen, so everyone who typed their
# details and left was previously invisible.
LEAD_COLUMNS = [
    'Date', 'Name', 'Email', 'Phone', 'City',
    'Email Opt-in', 'WhatsApp Opt-in',
    'Items', 'Cart Total (₪)', 'Coupon',
    'Source', 'Campaign',
    'Status', 'Last Updated', 'Order ID',
]

# Column letters within LEAD_COLUMNS, used by the row lookups below. Kept next
# to the header so a column added in the middle is an obvious two-line edit
# rather than a silent off-by-one in a range string.
LEAD_COL_EMAIL    = 'C'
LEAD_COL_STATUS   = 'M'
LEAD_COL_UPDATED  = 'N'
LEAD_COL_ORDER_ID = 'O'

# A lead only ever moves forward along this list. Without it a late-arriving
# beacon — a customer who reopens checkout after paying — would knock a row
# back from Purchased to Abandoned and put a buyer into the win-back list.
LEAD_STATUS_RANK = {'Abandoned': 0, 'Reached payment': 1, 'Purchased': 2}

# Serialises the read-then-write in the lead helpers. They run on background
# threads, so two customers finishing the details step together could otherwise
# both read "no such row" and append the same person twice.
_leads_lock = threading.Lock()

# Delivery fee (₪) by lowercased product category — the seed and the fallback,
# not the live figure: the owner edits these in the admin panel and the result
# lives in the store (see delivery_fees below). Mirrored in build.py, which runs
# at build time with no store to read. Pickup is always free.
DELIVERY_FEE_DEFAULT = {
    'dining table': 300,
    'coffee table': 100,
    'living room table': 100,
    'side table': 70,
    'nesting tables': 70,
    'stool': 50,
}

# A category fee nobody would type on purpose. Stops a fat-fingered admin entry
# from turning into a four-figure delivery charge on a real order.
DELIVERY_FEE_CEILING = 5000


def delivery_fees():
    """The live category → fee map: the defaults above with the admin's edits on
    top. The one reader of either dict, so the storefront, the charged total and
    the product pages cannot drift apart."""
    saved = load_store().get('delivery_fees') or {}
    return {**DELIVERY_FEE_DEFAULT, **saved}

# ── Home-page popup ───────────────────────────────────────────────────────────
# Every value the card shows, and whether it shows at all. The defaults are the
# copy that was hardcoded in js/event-popup.js; the owner's edits live in the
# store and are merged over the top by popup_config().
#
# `sale_enabled` replaces the old SALE_ENDS date. The popup used to expire its
# own sale line on a date written in the script, which had to be moved in step
# with the discount in /admin.html by hand — a gap in which the card promised
# 10% off that the cart no longer gave. An explicit switch the owner controls is
# one fewer thing to remember.
#
# `hide_after` is empty by default for the same reason: POPUP_ENDS used to
# silently retire the whole popup on a fixed date. `enabled` is the switch now,
# and the date is an optional extra for a run that really does end.
POPUP_DEFAULT = {
    'enabled':      True,
    'intro':        'Steelo Pop-Up at KIXBOX',
    'when':         '13.8–14.9',
    'venue':        'Come visit us in store!',
    'where':        '📍 Shenkin 57, Tel Aviv',
    'image':        'images/launch-invite-panel.jpg',
    'sale_enabled': False,
    'sale_intro':   'Special discount for launch week',
    'sale_title':   '10% off everything!',
    'sale_note':    'Valid until 22.8 — don’t miss out',
    'cta_text':     'Shop the Collection',
    'cta_url':      '#collection',
    'hide_after':   '',          # '' = runs until switched off
    'frequency':    'always',    # always | once | daily
    'delay_ms':     7000,
    # The running strip under the hero — see MARQUEE_FIELDS. The lines that
    # were hardcoded in index.html, with STEELL corrected.
    'marquee_1':    'WELCOME TO STEELO',
    'marquee_2':    'POP UP 📍 KIXBOX SHEINKIN 57 13.8-14.9',
    'marquee_3':    'STAINLESS STEEL 304',
}

# The home page's running strip. Edited on the Popup page because that is where
# the owner already changes what the home page announces, but independent of the
# card's switch: the strip runs whether or not the card does. An empty line is
# left out, and all three empty takes the strip off the page. Kept short — it is
# a single line of spaced capitals.
MARQUEE_FIELDS    = ('marquee_1', 'marquee_2', 'marquee_3')
MARQUEE_TEXT_MAX  = 80

POPUP_TEXT_FIELDS = ('intro', 'when', 'venue', 'where', 'sale_intro',
                     'sale_title', 'sale_note', 'cta_text') + MARQUEE_FIELDS
POPUP_FREQUENCIES = ('always', 'once', 'daily')
POPUP_TEXT_MAX    = 300
# `re`, not the `_re` alias: that import is further down the file and this
# runs at module load.
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


# ── Admin image uploads ───────────────────────────────────────────────────────
# Types the popup panel may be. Each maps to the bytes a real file of that type
# starts with, checked against the upload rather than trusting what the browser
# declared — a .txt renamed .png must not be written and then served as an image.
MEDIA_TYPES = {
    'image/jpeg': ('.jpg',  (b'\xff\xd8\xff',)),
    'image/png':  ('.png',  (b'\x89PNG\r\n\x1a\n',)),
    'image/webp': ('.webp', (b'RIFF',)),
}
MEDIA_MAX_BYTES = 2 * 1024 * 1024   # 2 MB — a popup panel is ~56 KB today
MEDIA_KEEP      = 10                # uploads retained; older ones are pruned
_MEDIA_NAME_RE  = re.compile(r'^[A-Za-z0-9._-]+$')


def _slug(value, limit=40):
    """A filename-safe stem from whatever the browser called the file."""
    stem = os.path.splitext(str(value or ''))[0]
    slug = re.sub(r'[^A-Za-z0-9]+', '-', stem).strip('-').lower()
    return (slug or 'upload')[:limit]


def save_media(filename, data_url):
    """Write one admin-uploaded image to the volume and return its URL.

    Raises ValueError with a message fit to show the admin — this is reached
    from a panel where somebody just picked the wrong file, so "that is not a
    JPG" is more use than a 500.

    The stored name carries a hash of the bytes, so a different picture is
    always a different URL and no cache anywhere can keep serving the old one.
    Re-picking the same file is a no-op — same name, no second copy. The same
    image renamed does write a second copy, which prune_media sweeps up; that
    is the cost of keeping the original filename in the URL, where it makes the
    volume readable.
    """
    head, _, encoded = str(data_url or '').partition(',')
    if not encoded or not head.startswith('data:') or ';base64' not in head:
        raise ValueError('Expected a base64 data URL')
    declared = head[5:].split(';', 1)[0].strip().lower()
    if declared not in MEDIA_TYPES:
        raise ValueError('Use a JPG, PNG or WEBP image')
    try:
        raw = __import__('base64').b64decode(encoded, validate=True)
    except Exception:
        raise ValueError('Could not read that file')
    if not raw:
        raise ValueError('That file is empty')
    if len(raw) > MEDIA_MAX_BYTES:
        raise ValueError(f'Keep it under {MEDIA_MAX_BYTES // (1024 * 1024)} MB')
    ext, magic = MEDIA_TYPES[declared]
    if not any(raw.startswith(m) for m in magic):
        raise ValueError('That file is not really a ' + declared.split('/')[1].upper())

    os.makedirs(MEDIA_DIR, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()[:12]
    name   = f'{_slug(filename)}-{digest}{ext}'
    path   = os.path.join(MEDIA_DIR, name)
    if not os.path.exists(path):
        tmp = path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(raw)
        os.replace(tmp, path)
    prune_media(keep=name)
    return '/media/' + name


def prune_media(keep=''):
    """Keep the newest MEDIA_KEEP uploads and the one just written.

    Old artwork is never referenced again once the popup points elsewhere, and
    the volume is small. Deliberately does not try to work out what is still in
    use — the newest handful always covers the current image and a few undos.
    """
    try:
        names = [n for n in os.listdir(MEDIA_DIR) if _MEDIA_NAME_RE.match(n)]
        names.sort(key=lambda n: os.path.getmtime(os.path.join(MEDIA_DIR, n)),
                   reverse=True)
        for name in names[MEDIA_KEEP:]:
            if name != keep:
                os.remove(os.path.join(MEDIA_DIR, name))
    except Exception as e:
        print(f'  [Media] prune failed: {e}')


def media_path(name):
    """The on-disk path for a /media/ request, or None if the name is not one we
    would ever have written. Rejects traversal outright rather than relying on
    the realpath check alone."""
    if not name or not _MEDIA_NAME_RE.match(name) or name.startswith('.'):
        return None
    path = os.path.realpath(os.path.join(MEDIA_DIR, name))
    if os.path.dirname(path) != os.path.realpath(MEDIA_DIR):
        return None
    return path if os.path.isfile(path) else None


def popup_config():
    """The live popup settings: the defaults above with the admin's edits on
    top. The one reader of either dict."""
    saved = load_store().get('popup') or {}
    return {**POPUP_DEFAULT, **saved}


def _clean_popup_url(value, fallback):
    """A link the card may point at. Relative paths and in-page anchors are the
    normal case; an absolute URL has to be https. Anything else — javascript:
    above all — falls back rather than being stored."""
    url = str(value or '').strip()[:500]
    if not url:
        return fallback
    low = url.lower()
    if low.startswith(('#', '/')) or low.startswith('https://'):
        return url
    return fallback


def save_popup_config(cfg):
    """Persist the popup settings the admin panel posted.

    Stores only what differs from POPUP_DEFAULT, as save_delivery_fees does, so
    a later deploy that changes the default copy still shows up instead of being
    shadowed forever by whatever the panel last had on screen.

    Everything is validated here rather than trusted: this is the only writer,
    and the values end up in a page served to every visitor.
    """
    if not isinstance(cfg, dict):
        return {}
    clean = {}
    for key in POPUP_TEXT_FIELDS:
        if key in cfg:
            limit = MARQUEE_TEXT_MAX if key in MARQUEE_FIELDS else POPUP_TEXT_MAX
            clean[key] = str(cfg[key] if cfg[key] is not None else '').strip()[:limit]
    for key in ('enabled', 'sale_enabled'):
        if key in cfg:
            clean[key] = bool(cfg[key])
    if 'image' in cfg:
        clean['image'] = _clean_popup_url(cfg['image'], POPUP_DEFAULT['image'])
    if 'cta_url' in cfg:
        clean['cta_url'] = _clean_popup_url(cfg['cta_url'], POPUP_DEFAULT['cta_url'])
    if 'frequency' in cfg:
        freq = str(cfg['frequency'] or '').strip().lower()
        clean['frequency'] = freq if freq in POPUP_FREQUENCIES else POPUP_DEFAULT['frequency']
    if 'delay_ms' in cfg:
        try:
            clean['delay_ms'] = max(0, min(int(cfg['delay_ms']), 120000))
        except (TypeError, ValueError):
            clean['delay_ms'] = POPUP_DEFAULT['delay_ms']
    if 'hide_after' in cfg:
        raw = str(cfg['hide_after'] or '').strip()
        clean['hide_after'] = raw if _DATE_RE.match(raw) else ''
    # Merged over what is already stored, key by key, rather than replacing the
    # lot: a caller that sends three fields means to change three fields, and
    # replacing would silently reset everything it left out.
    #
    # Only differences are kept, so the defaults above stay the source of truth
    # — which also makes posting a default the way to reset one field, since the
    # value is then dropped from the diff rather than written over it.
    with _store_lock:
        store  = load_store()
        merged = dict(store.get('popup') or {})
        for key, value in clean.items():
            if value == POPUP_DEFAULT.get(key):
                merged.pop(key, None)
            else:
                merged[key] = value
        store['popup'] = merged
        save_store()
    return popup_config()


def popup_is_live(cfg=None):
    """Whether the card should be injected at all. The optional hide_after date
    is inclusive of the whole day, the way the script's own date check was."""
    cfg = cfg or popup_config()
    if not cfg.get('enabled'):
        return False
    ends = str(cfg.get('hide_after') or '').strip()
    if _DATE_RE.match(ends):
        try:
            cutoff = __import__('datetime').datetime.strptime(
                ends + ' 23:59:59', '%Y-%m-%d %H:%M:%S')
            if __import__('datetime').datetime.now() > cutoff:
                return False
        except ValueError:
            pass
    return True


def render_popup_js():
    """window.STEELO_POPUP for the home page.

    Its own file rather than an addition to data.js: data.js is fetched by every
    product page, and the popup only ever runs on the home page.

    `enabled` here is the resolved answer — the switch and the optional end date
    folded into one boolean — so the browser has no date arithmetic to get wrong.
    """
    cfg = dict(popup_config())
    cfg['enabled'] = popup_is_live(cfg)
    return ('/* Generated by server.py from the admin panel — do not edit. */\n'
            'window.STEELO_POPUP = '
            + json.dumps(cfg, ensure_ascii=False) + ';\n')


def get_sheets_service():
    """Return an authenticated Google Sheets service, or None if not configured.
    Credentials can come from:
      1. GOOGLE_CREDENTIALS_JSON env var (JSON string) — used on Railway
      2. credentials.json file in the project directory — used locally
    """
    if not SHEET_ID:
        return None
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        creds_json = os.environ.get('GOOGLE_CREDENTIALS_JSON', '')
        if creds_json:
            info = json.loads(creds_json)
            creds = service_account.Credentials.from_service_account_info(
                info, scopes=['https://www.googleapis.com/auth/spreadsheets']
            )
        elif os.path.exists(CREDENTIALS_FILE):
            creds = service_account.Credentials.from_service_account_file(
                CREDENTIALS_FILE,
                scopes=['https://www.googleapis.com/auth/spreadsheets'],
            )
        else:
            return None

        return build('sheets', 'v4', credentials=creds, cache_discovery=False)
    except Exception as e:
        print(f'  [Sheets] Could not build service: {e}')
        return None


def ensure_sheet_tab(service, tab):
    """Create the tab if it doesn't exist (used for the auto test tabs)."""
    try:
        meta = service.spreadsheets().get(spreadsheetId=SHEET_ID).execute()
        titles = [s['properties']['title'] for s in meta.get('sheets', [])]
        if tab not in titles:
            service.spreadsheets().batchUpdate(
                spreadsheetId=SHEET_ID,
                body={'requests': [{'addSheet': {'properties': {'title': tab}}}]},
            ).execute()
            print(f'  [Sheets] Created tab "{tab}"')
    except Exception as e:
        print(f'  [Sheets] ensure_sheet_tab({tab}) error: {e}')


def ensure_header_row(service, tab='orders'):
    """Keep the orders/orders_test header row in sync with SHEET_COLUMNS."""
    try:
        service.spreadsheets().values().update(
            spreadsheetId=SHEET_ID,
            range=f'{tab}!A1',
            valueInputOption='RAW',
            body={'values': [SHEET_COLUMNS]},
        ).execute()
    except Exception as e:
        print(f'  [Sheets] Header row error: {e}')


def append_marketing_row(service, order, tab='marketing'):
    """Append the customer's contact + consent to the marketing tab."""
    yes_no = lambda v: 'TRUE' if v else 'FALSE'
    row = [
        order.get('date', ''),
        order.get('name', ''),
        order.get('email', ''),
        order.get('phone', ''),
        yes_no(order.get('optin_email')),
        yes_no(order.get('optin_wa')),
        order.get('order_id', ''),
    ]
    try:
        ensure_sheet_tab(service, tab)
        service.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=f'{tab}!A1',
            valueInputOption='RAW', body={'values': [MARKETING_COLUMNS]},
        ).execute()
        service.spreadsheets().values().append(
            spreadsheetId=SHEET_ID, range=f'{tab}!A1',
            valueInputOption='RAW', insertDataOption='INSERT_ROWS',
            body={'values': [row]},
        ).execute()
        print(f'  [Sheets] Marketing row for {order.get("email","")} → {tab} ✓')
        return True
    except Exception as e:
        print(f'  [Sheets] Marketing append error: {e}')
        return False


def _lead_row(lead, status, updated):
    """Build one leads row in LEAD_COLUMNS order."""
    yes_no = lambda v: 'TRUE' if v else 'FALSE'
    return [
        lead.get('date', ''),
        lead.get('name', ''),
        lead.get('email', ''),
        lead.get('phone', ''),
        lead.get('city', ''),
        yes_no(lead.get('optin_email')),
        yes_no(lead.get('optin_wa')),
        lead.get('items_summary', ''),
        lead.get('cart_total', 0),
        lead.get('coupon_code', ''),
        lead.get('source', ''),
        lead.get('campaign', ''),
        status,
        updated,
        lead.get('order_id', ''),
    ]


def _lead_now():
    """Israel time, as the orders tab shows it. datetime.now() alone is the
    container's UTC, which put every lead two or three hours early."""
    return _il_now().strftime('%d/%m/%Y %H:%M')


def ensure_lead_tab(service, tab):
    """Create the leads tab if missing and keep its header row in sync."""
    ensure_sheet_tab(service, tab)
    service.spreadsheets().values().update(
        spreadsheetId=SHEET_ID, range=f'{tab}!A1',
        valueInputOption='RAW', body={'values': [LEAD_COLUMNS]},
    ).execute()


def find_lead_row(service, tab, email='', order_id=''):
    """Return the 1-indexed row for this lead, or None.

    Email is the key: one row per person, so a shopper who abandons twice
    updates their row instead of appearing twice in the win-back list. Order ID
    is the fallback for the purchase callback, which often has only that — by
    then _pending_orders has been popped and the email is gone.
    """
    if email:
        col, needle = LEAD_COL_EMAIL, email.strip().lower()
    elif order_id:
        col, needle = LEAD_COL_ORDER_ID, order_id.strip().lower()
    else:
        return None
    try:
        result = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f'{tab}!{col}:{col}'
        ).execute()
        rows = result.get('values', [])
        for i, row in enumerate(rows):
            if row and str(row[0]).strip().lower() == needle:
                return i + 1  # 1-indexed, and row 1 is the header
        return None
    except Exception as e:
        print(f'  [Sheets] find_lead_row error: {e}')
        return None


def upsert_lead_row(service, lead, tab='leads'):
    """Record someone who finished the details step, keyed on their email.

    Appends a new row, or refreshes the existing one with the newer cart. The
    status only ever moves forward (see LEAD_STATUS_RANK), and an Order ID
    already on the row is never blanked by a later beacon that has none.
    """
    email = str(lead.get('email', '')).strip()
    if not email:
        return False
    try:
        with _leads_lock:
            ensure_lead_tab(service, tab)
            row_num = find_lead_row(service, tab, email=email)
            status  = 'Abandoned'
            if row_num:
                existing = service.spreadsheets().values().get(
                    spreadsheetId=SHEET_ID, range=f'{tab}!A{row_num}:O{row_num}'
                ).execute().get('values', [[]])
                existing = existing[0] if existing else []
                cell = lambda i: existing[i] if len(existing) > i else ''
                prev_status = cell(12)
                if LEAD_STATUS_RANK.get(prev_status, -1) > LEAD_STATUS_RANK[status]:
                    status = prev_status
                if not lead.get('order_id'):
                    lead = dict(lead, order_id=cell(14))
                service.spreadsheets().values().update(
                    spreadsheetId=SHEET_ID, range=f'{tab}!A{row_num}:O{row_num}',
                    valueInputOption='RAW',
                    body={'values': [_lead_row(lead, status, _lead_now())]},
                ).execute()
                print(f'  [Sheets] Lead {email} updated (row {row_num}) → {tab} ✓')
            else:
                service.spreadsheets().values().append(
                    spreadsheetId=SHEET_ID, range=f'{tab}!A1',
                    valueInputOption='RAW', insertDataOption='INSERT_ROWS',
                    body={'values': [_lead_row(lead, status, _lead_now())]},
                ).execute()
                print(f'  [Sheets] Lead {email} added → {tab} ✓')
        return True
    except Exception as e:
        print(f'  [Sheets] Lead upsert error: {e}')
        return False


def mark_lead_status(service, status, email='', order_id='', tab='leads'):
    """Move a lead forward to `status`, stamping the Order ID if one is known.

    Silent when there is no matching row: a lead is best-effort, and a customer
    whose beacon was blocked must not turn a payment into an error.

    The Order ID is stamped even when the status stays put. Each payment
    attempt is a new order, and the purchase callback finds the lead by it, so
    a row holding only the first attempt's ID left everyone who paid on a
    retry stuck at 'Reached payment'.
    """
    try:
        with _leads_lock:
            row_num = find_lead_row(service, tab, email=email, order_id=order_id)
            if not row_num:
                return False
            if order_id:
                service.spreadsheets().values().update(
                    spreadsheetId=SHEET_ID,
                    range=f'{tab}!{LEAD_COL_ORDER_ID}{row_num}',
                    valueInputOption='RAW', body={'values': [[order_id]]},
                ).execute()
            prev = service.spreadsheets().values().get(
                spreadsheetId=SHEET_ID, range=f'{tab}!{LEAD_COL_STATUS}{row_num}'
            ).execute().get('values', [['']])
            prev = prev[0][0] if prev and prev[0] else ''
            if LEAD_STATUS_RANK.get(prev, -1) >= LEAD_STATUS_RANK.get(status, 0):
                return True
            service.spreadsheets().values().update(
                spreadsheetId=SHEET_ID,
                range=f'{tab}!{LEAD_COL_STATUS}{row_num}:{LEAD_COL_UPDATED}{row_num}',
                valueInputOption='RAW', body={'values': [[status, _lead_now()]]},
            ).execute()
            print(f'  [Sheets] Lead row {row_num} → {status} ✓')
        return True
    except Exception as e:
        print(f'  [Sheets] mark_lead_status error: {e}')
        return False


def mark_order_status(service, order_id, status, payment_ref='', tab='orders'):
    """Set one order's Status, and Tranzila's reference for it.

    Every outcome of a payment attempt comes through here, which is the point:
    a row left at 'Pending Payment' used to mean three different things at once
    — still at the card form, declined, or paid with the callback lost — and the
    owner could not tell them apart.
    """
    if not order_id:
        # Refusing beats searching for '': the lookup below would find nothing,
        # log 'not found', and hide the fact that a payment result arrived with
        # no order attached to it.
        print(f'  [Sheets] Cannot mark status {status!r} — no order_id given')
        return False
    try:
        result = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f'{tab}!A:A'
        ).execute()
        rows = result.get('values', [])
        for i, row in enumerate(rows):
            if row and row[0] == order_id:
                row_num = i + 1  # 1-indexed
                service.spreadsheets().values().update(
                    spreadsheetId=SHEET_ID,
                    range=f'{tab}!{ORDER_COL_STATUS}{row_num}',
                    valueInputOption='RAW',
                    body={'values': [[status]]},
                ).execute()
                if payment_ref:
                    service.spreadsheets().values().update(
                        spreadsheetId=SHEET_ID,
                        range=f'{tab}!{ORDER_COL_PAYMENT_REF}{row_num}',
                        valueInputOption='RAW',
                        body={'values': [[payment_ref]]},
                    ).execute()
                print(f'  [Sheets] Order {order_id} → {status} (row {row_num}) ✓')
                return True
        print(f'  [Sheets] Order {order_id} not found in {tab} to mark {status}')
        return False
    except Exception as e:
        print(f'  [Sheets] mark_order_status error: {e}')
        return False


def mark_order_paid(service, order_id, payment_ref=''):
    """Kept as the name the payment paths read best at their call sites."""
    return mark_order_status(service, order_id, ORDER_STATUS_PAID, payment_ref)


def append_order_to_sheet(service, order, tab='orders'):
    """Append one order row to the orders (or orders_test) tab."""
    items_summary = '; '.join(
        f"{i['name']} ×{i['qty']} (₪{i['price']})"
        for i in order.get('items', [])
    )
    row = [
        order.get('order_id', ''),
        order.get('date', ''),
        order.get('name', ''),
        order.get('email', ''),
        order.get('phone', ''),
        order.get('address', ''),
        order.get('apartment', ''),
        order.get('city', ''),
        order.get('postal_code', ''),
        order.get('country', 'Israel'),
        order.get('notes', ''),
        items_summary,
        order.get('total', 0),
        order.get('status_override', 'New'),
        order.get('floor', ''),
        'איסוף עצמי' if order.get('delivery_method') == 'pickup' else 'משלוח',
        order.get('delivery_fee', 0),
        # The pair deal shares the coupon columns rather than getting its own:
        # Status is addressed as column N, so nothing may go in before it. An
        # order with a coupon that combines with the deal names both, and the
        # amount is everything that came off the items.
        ' + '.join(filter(None, [order.get('coupon_code', ''),
                                 'מבצע זוג' if order.get('pair_discount') else ''])),
        (order.get('coupon_discount', 0) or 0) + (order.get('pair_discount', 0) or 0),
        order.get('payment_ref', ''),
    ]
    try:
        ensure_sheet_tab(service, tab)
        ensure_header_row(service, tab)
        service.spreadsheets().values().append(
            spreadsheetId=SHEET_ID,
            range=f'{tab}!A1',
            valueInputOption='RAW',
            insertDataOption='INSERT_ROWS',
            body={'values': [row]},
        ).execute()
        print(f'  [Sheets] Order {order["order_id"]} appended → {tab} ✓')
        return True
    except Exception as e:
        print(f'  [Sheets] Append error: {e}')
        return False


# ── Email receipts ───────────────────────────────────────────────────────────
GMAIL_USER     = 'steelo.designers@gmail.com'
GMAIL_PASSWORD = os.environ.get('GMAIL_APP_PASSWORD', '')

def send_receipt_email(order):
    if not GMAIL_PASSWORD:
        print('  [Email] GMAIL_APP_PASSWORD not set — skipping receipt email')
        return False
    to_email = order.get('email', '')
    if not to_email:
        print('  [Email] No customer email in order — skipping')
        return False

    order_id  = order.get('order_id', '')
    name      = order.get('name', 'Valued Customer')
    items     = order.get('items', [])
    total     = order.get('total', 0)
    date      = order.get('date', '')
    address_parts = [
        order.get('address', ''), order.get('apartment', ''),
        order.get('city', ''), order.get('postal_code', ''),
        order.get('country', ''),
    ]
    address = ', '.join(p for p in address_parts if p)

    items_html = ''.join(
        f'<tr><td style="padding:8px 0;border-bottom:1px solid #e8e2da;">{i.get("name","")}</td>'
        f'<td style="padding:8px 0;border-bottom:1px solid #e8e2da;text-align:center;">×{i.get("qty",1)}</td>'
        f'<td style="padding:8px 0;border-bottom:1px solid #e8e2da;text-align:right;">₪{i.get("price",0)}</td></tr>'
        for i in items
    )

    html = f"""
<html><body style="margin:0;padding:0;background:#f5f0eb;font-family:Georgia,serif;">
<div style="max-width:560px;margin:40px auto;background:#faf7f4;border:1px solid #e8e2da;">
  <div style="background:#1a1714;padding:32px 40px;">
    <p style="font-family:Helvetica,sans-serif;font-size:10px;letter-spacing:4px;text-transform:uppercase;color:#c8b89a;margin:0;">STEELO</p>
  </div>
  <div style="padding:40px;">
    <h1 style="font-weight:300;font-size:28px;color:#1a1714;margin:0 0 8px;">Thank you, {name}.</h1>
    <p style="font-family:Helvetica,sans-serif;font-size:13px;color:#6b6560;margin:0 0 32px;">Your order has been received and is being processed.</p>

    <table width="100%" cellpadding="0" cellspacing="0" style="font-family:Helvetica,sans-serif;font-size:13px;color:#1a1714;">
      <tr>
        <th style="text-align:left;padding-bottom:12px;border-bottom:2px solid #1a1714;font-size:10px;letter-spacing:2px;text-transform:uppercase;font-weight:500;">Item</th>
        <th style="text-align:center;padding-bottom:12px;border-bottom:2px solid #1a1714;font-size:10px;letter-spacing:2px;text-transform:uppercase;font-weight:500;">Qty</th>
        <th style="text-align:right;padding-bottom:12px;border-bottom:2px solid #1a1714;font-size:10px;letter-spacing:2px;text-transform:uppercase;font-weight:500;">Price</th>
      </tr>
      {items_html}
      <tr>
        <td colspan="2" style="padding:16px 0 0;font-size:10px;letter-spacing:2px;text-transform:uppercase;font-weight:500;">Total</td>
        <td style="padding:16px 0 0;text-align:right;font-size:18px;font-family:Georgia,serif;">₪{total}</td>
      </tr>
    </table>

    <div style="margin-top:32px;padding-top:24px;border-top:1px solid #e8e2da;font-family:Helvetica,sans-serif;font-size:12px;color:#6b6560;line-height:1.8;">
      <p style="margin:0 0 4px;"><strong style="color:#1a1714;">Order</strong> {order_id}</p>
      <p style="margin:0 0 4px;"><strong style="color:#1a1714;">Date</strong> {date}</p>
      {'<p style="margin:0;"><strong style="color:#1a1714;">Delivery to</strong> ' + address + '</p>' if address else ''}
    </div>

    <p style="margin:32px 0 0;font-family:Helvetica,sans-serif;font-size:12px;color:#6b6560;line-height:1.8;">
      Each piece is made to order. Lead time is 5-10 business days.<br>
      We will be in touch with delivery details.<br><br>
      <a href="mailto:steelo.designers@gmail.com" style="color:#1a1714;">steelo.designers@gmail.com</a>
    </p>
  </div>
  <div style="background:#1a1714;padding:20px 40px;">
      <p style="font-family:Helvetica,sans-serif;font-size:10px;letter-spacing:2px;text-transform:uppercase;color:#6b6560;margin:0;">ריהיאי נירוסטה על-זמניים · Made in Israel</p>
  </div>
</div>
</body></html>"""

    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = f'Your STEELO order — {order_id}'
        msg['From']    = f'STEELO <{GMAIL_USER}>'
        msg['To']      = to_email
        msg['Reply-To'] = GMAIL_USER
        msg.attach(MIMEText(html, 'html', 'utf-8'))

        with smtplib.SMTP('smtp.gmail.com', 587) as smtp:
            smtp.starttls()
            smtp.login(GMAIL_USER, GMAIL_PASSWORD)
            smtp.sendmail(GMAIL_USER, to_email, msg.as_string())

        print(f'  [Email] Receipt sent to {to_email} ✓')
        return True
    except Exception as e:
        print(f'  [Email] Failed to send to {to_email}: {e}')
        return False


# ── Tranzila hosted payment page ──────────────────────────────────────────────
TRANZILA_TERMINAL    = os.environ.get('TRANZILA_TERMINAL', 'fxpsteelo')
TRANZILA_PASSWORD    = os.environ.get('TRANZILA_PASSWORD', '')
TRANZILA_HANDSHAKE_URL = 'https://api.tranzila.com/v1/handshake/create'
TRANZILA_IFRAME_BASE   = f'https://direct.tranzila.com/{TRANZILA_TERMINAL}/iframenew.php'

# Instalments (תשלומים) offered on the Tranzila page. Every transaction was
# single-payment until now because cred_type was pinned to '1' and no maxpay was
# ever sent — for a shop selling ₪450–₪5,500 tables, that made a ₪5,500 dining
# table one payment or nothing.
#
# Set to 1 to withdraw the option entirely: cred_type goes back to '1' and no
# maxpay is sent, which is exactly the behaviour that shipped before this. That
# is the kill switch if the acquirer ever pulls the authorisation.
MAX_PAYMENTS = 3

# In-memory pending orders (order_id → order dict).
# Tranzila redirects back to us after payment; we look up the order then save it.
_pending_orders: dict = {}


# ── Meta Purchase de-duplication ─────────────────────────────────────────────
# A single payment can reach us down several different paths: Tranzila's GET
# redirect to /payment-success, the Apple Pay bridge POSTing to the same URL,
# /?payment=success, the browser's own /payment/confirm call, and the legacy
# /payment-result. Each of them legitimately confirms the order — but Meta must
# see exactly one Purchase, so the first one through claims the order_id here
# and the rest are no-ops.
#
# Bounded because this process is long-lived: order IDs are only needed for the
# few seconds in which the duplicate paths fire.
_purchase_sent: dict = {}          # order_id → timestamp
_purchase_lock = threading.Lock()
PURCHASE_TTL = 3600


def claim_purchase(order_id):
    """Reserve this order for reporting. True for the first caller only."""
    if not order_id:
        return False
    now = time.time()
    with _purchase_lock:
        for oid, ts in list(_purchase_sent.items()):
            if now - ts > PURCHASE_TTL:
                del _purchase_sent[oid]
        if order_id in _purchase_sent:
            return False
        _purchase_sent[order_id] = now
        return True


# ── Auth helpers ─────────────────────────────────────────────────────────────
def check_admin_token(handler):
    """Return True if the request carries the correct admin token."""
    auth = handler.headers.get('Authorization', '')
    return auth == f'Bearer {ADMIN_TOKEN}'

def rate_check(ip, bucket='payment', limit=RATE_LIMIT):
    """Return True if the IP is within the allowed rate. Prunes old entries.

    Bucketed so that trying a few coupon codes cannot use up the payment
    allowance — a shopper who mistypes a code twice must still be able to pay.
    """
    now = time.time()
    key = (bucket, ip)
    timestamps = [t for t in _rate.get(key, []) if now - t < RATE_WINDOW]
    _rate[key] = timestamps
    if len(timestamps) >= limit:
        return False
    _rate[key].append(now)
    return True

# ── Validation helpers ────────────────────────────────────────────────────────
import re as _re

# Shared by validate_order and build_lead, so a lead is held to exactly the same
# standard as an order: a contact detail that could not have been checked out
# with is not worth writing to the leads list either.
EMAIL_RE = r'^[^@\s]+@[^@\s]+\.[^@\s]+$'
PHONE_RE = r'^[\d\s\+\-\(\)]{7,20}$'

def validate_order(order):
    """
    Validate required order fields server-side.
    Returns (ok: bool, error: str)
    """
    required = ['name', 'email', 'phone']
    # Shipping address is only required when the order is delivered (not pickup).
    # Postal code is optional: couriers deliver on street and city.
    if order.get('delivery_method') != 'pickup':
        required += ['address', 'city']
    for field in required:
        val = str(order.get(field, '')).strip()
        if not val:
            return False, f'Missing required field: {field}'
        if len(val) > 200:
            return False, f'Field too long: {field}'

    email = str(order.get('email', '')).strip()
    if not _re.match(EMAIL_RE, email):
        return False, 'Invalid email address'

    phone = str(order.get('phone', '')).strip()
    if not _re.match(PHONE_RE, phone):
        return False, 'Invalid phone number'

    items = order.get('items', [])
    if not items or not isinstance(items, list):
        return False, 'Order must have at least one item'

    # The storefront already keeps sold-out products out of the cart; this is
    # for a cart filled before the switch was flipped, or one forged outright.
    # Hebrew, unlike the messages above, because checkout shows it as written.
    catalog = products_by_id()
    for item in items:
        p = catalog.get(str(item.get('id') or '')) if isinstance(item, dict) else None
        if p and p.get('sold_out'):
            return False, f'{p["name"]} אזל מהמלאי — יש להסיר אותו מהסל כדי להמשיך'

    return True, ''


def _is_test_order(order):
    """True for an order containing the hidden 'test' product."""
    if not order:
        return False
    return any(str(i.get('id')) == 'test'
               for i in (order.get('items') or []) if isinstance(i, dict))


def build_lead(data):
    """Normalise a /lead beacon into a leads row dict, or None if unusable.

    The cart total is recomputed from the item list rather than taken from the
    browser. Nothing is charged from it, but a figure in a sheet the owner makes
    win-back decisions on should still be one the server stands behind. It is
    the item subtotal only — delivery is not settled until the summary step.
    """
    clip  = lambda v, n=200: str(v if v is not None else '').strip()[:n]
    email = clip(data.get('email')).lower()
    phone = clip(data.get('phone'), 40)
    name  = clip(data.get('name'))
    if not name or not _re.match(EMAIL_RE, email) or not _re.match(PHONE_RE, phone):
        return None

    items = data.get('items')
    items = items[:50] if isinstance(items, list) else []
    parts, total = [], 0.0
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            qty   = max(0, min(int(it.get('qty', 0)), 999))
            price = max(0.0, min(float(it.get('price', 0)), 1_000_000.0))
        except (TypeError, ValueError):
            continue
        total += qty * price
        parts.append(f"{clip(it.get('name'), 80)} ×{qty} (₪{price:g})")

    source = clip(data.get('source'), 40)
    return {
        'date':        _lead_now(),
        'name':        name,
        'email':       email,
        'phone':       phone,
        'city':        clip(data.get('city'), 80),
        'optin_email': bool(data.get('optin_email')),
        'optin_wa':    bool(data.get('optin_wa')),
        'items_summary': '; '.join(parts)[:2000],
        'cart_total':  round(total, 2),
        'coupon_code': clip(data.get('coupon_code'), 40).upper(),
        'source':      source if source in analytics.SOURCES else 'direct',
        'campaign':    clip(data.get('campaign'), 120),
    }

# ── Persistent store ──────────────────────────────────────────────────────────
# Railway's container filesystem is ephemeral: anything written next to
# server.py is gone on the next restart or deploy. That is why admin discounts
# kept vanishing from the live site — /admin/save rewrote js/data.js inside the
# container and the next restart restored the git copy. Everything the admin can
# change, plus the coupon redemption counters, lives in one JSON file on a
# mounted volume instead. STEELO_DATA_DIR points at that volume in production;
# locally it falls back to the repo directory.
#
# The store holds *overrides*, not a copy of the catalogue: js/data.js in git
# stays the source of truth for products, and the store records only the fields
# the admin actually edited. So a product added or re-photographed through a PR
# still appears, and a save cannot silently drop fields the admin panel doesn't
# model — it has no idea `material` or CATEGORY_ORDER exist.
#
# RAILWAY_VOLUME_MOUNT_PATH is set by Railway itself the moment a volume is
# attached, so attaching one is the only step needed — there is no second
# setting to forget. STEELO_DATA_DIR stays as an override for anything else.
STORE_DIR  = (os.environ.get('STEELO_DATA_DIR')
              or os.environ.get('RAILWAY_VOLUME_MOUNT_PATH')
              or BASE_DIR)
STORE_PATH = os.path.join(STORE_DIR, 'store.json')
# Admin-uploaded images. On the volume, not in the repo: anything written next
# to server.py is gone on the next deploy, which is the whole reason the store
# lives out here. Served by /media/<name>.
MEDIA_DIR  = os.path.join(STORE_DIR, 'media')

_store_lock = threading.RLock()
_store: dict = {}
_store_rev  = 0        # bumped on every write; keys the rendered-page caches


def _empty_store():
    return {'version': 1, 'overrides': {}, 'extra_products': [],
            'delivery_fees': {}, 'popup': {}, 'pair_deal': {},
            'coupons': [], 'redemptions': []}


def load_store():
    """The store, read from disk once and then kept in memory."""
    global _store
    with _store_lock:
        if _store:
            return _store
        data = _empty_store()
        try:
            with open(STORE_PATH, encoding='utf-8') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                for key in data:
                    if key in loaded and isinstance(loaded[key], type(data[key])):
                        data[key] = loaded[key]
            print(f'  [Store] Loaded {STORE_PATH} '
                  f'({len(data["overrides"])} overrides, {len(data["coupons"])} coupons)')
        except FileNotFoundError:
            print(f'  [Store] No store at {STORE_PATH} yet — starting empty')
        except Exception as e:
            print(f'  [Store] Could not read {STORE_PATH}: {e} — starting empty')
        _store = data
        return _store


def save_store():
    """Write the store out atomically — a crash mid-write must not truncate it."""
    global _store_rev
    with _store_lock:
        os.makedirs(STORE_DIR, exist_ok=True)
        tmp = STORE_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(_store, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STORE_PATH)
        _store_rev += 1
        return _store


def store_rev():
    with _store_lock:
        return _store_rev


# ── Catalogue ─────────────────────────────────────────────────────────────────
# Fields the admin may override. `material`, and anything else added to data.js
# later, is deliberately not here: it stays whatever git says.
OVERRIDABLE = ('name', 'category', 'price', 'discount', 'dimensions',
               'description', 'images', 'delivery_fee', 'sold_out')

# Overridable fields that are whole numbers. `delivery_fee` is deliberately not
# in here: absent means "use my category's fee" and 0 means free delivery, so
# unlike price and discount it must survive as None rather than becoming 0.
INT_FIELDS = ('price', 'discount')

# Overridable on/off switches. `sold_out` keeps a product on the site — grid
# card, product page, catalogue row — while nothing can buy it.
BOOL_FIELDS = ('sold_out',)


def _clean_fee(value):
    """One delivery amount: a whole number in 0..DELIVERY_FEE_CEILING, or None
    meaning "use my category's fee". Empty string and junk both read as None, so
    clearing the box in the admin panel puts the product back on its category."""
    if value is None or value == '':
        return None
    try:
        return max(0, min(int(value), DELIVERY_FEE_CEILING))
    except (TypeError, ValueError):
        return None


def _coerce_override(key, value):
    """Normalise one overridable field, on the way into the store and on the way
    out into the catalogue. Both directions must agree or a saved value would
    read back as a change and never settle."""
    if key in INT_FIELDS:
        return int(value or 0)
    if key in BOOL_FIELDS:
        return bool(value)
    if key == 'delivery_fee':
        return _clean_fee(value)
    return value


def _js_str(block, field):
    """Read a single-quoted JS string field out of one product block."""
    m = _re.search(field + r":\s*'((?:[^'\\]|\\.)*)'", block)
    if not m:
        return ''
    return m.group(1).replace("\\'", "'").replace('\\\\', '\\')


def _js_int(block, field, default=0):
    m = _re.search(field + r':\s*(\d+)', block)
    return int(m.group(1)) if m else default


def _parse_products_js(src):
    """Products from a data.js source as {id: {...}}.

    Regex rather than a real JS parse: the file is machine-regular, and the
    server must not depend on node the way build.py can — build.py runs on a
    laptop, this runs in the container.
    """
    out = {}
    starts = [m.start() for m in _re.finditer(r"\bid:\s*'", src)]
    for i, start in enumerate(starts):
        end   = starts[i + 1] if i + 1 < len(starts) else len(src)
        block = src[start:end]
        pid   = _js_str(block, 'id')
        if not pid:
            continue
        images = _re.search(r'images:\s*\[(.*?)\]', block, _re.DOTALL)
        out[pid] = {
            'id':          pid,
            'name':        _js_str(block, 'name'),
            'category':    _js_str(block, 'category'),
            'dimensions':  _js_str(block, 'dimensions'),
            'description': _js_str(block, 'description'),
            'price':       _js_int(block, 'price'),
            'discount':    _js_int(block, 'discount'),
            'images':      _re.findall(r"'([^']*)'", images.group(1)) if images else [],
            # Read rather than assumed False, so the admin's diff stays a diff:
            # only a product whose state differs from git's gets an override.
            'sold_out':    bool(_re.search(r'\bsold_out:\s*true\b', block)),
        }
    return out


_repo_src_cache = (None, '')     # (mtime, source)


def _repo_data_js():
    """The git copy of data.js, cached on its mtime so a deploy that changes the
    catalogue is picked up without a restart."""
    global _repo_src_cache
    try:
        stamp = os.path.getmtime(DATA_JS)
    except OSError:
        return ''
    if _repo_src_cache[0] == stamp:
        return _repo_src_cache[1]
    with open(DATA_JS, encoding='utf-8') as f:
        src = f.read()
    _repo_src_cache = (stamp, src)
    return src


def products_by_id():
    """The catalogue as the storefront sees it: git's data.js with the admin's
    overrides applied. The single place the server reads product data, so
    delivery fees, order totals and invoice lines can never drift apart."""
    store    = load_store()
    override = store.get('overrides', {})
    catalog  = _parse_products_js(_repo_data_js())
    for extra in store.get('extra_products', []):
        pid = str(extra.get('id', '')).strip()
        if pid:
            catalog[pid] = {
                'id': pid, 'name': extra.get('name', ''),
                'category': extra.get('category', ''),
                'dimensions': extra.get('dimensions', ''),
                'price': int(extra.get('price', 0) or 0),
                'discount': int(extra.get('discount', 0) or 0),
                'delivery_fee': _clean_fee(extra.get('delivery_fee')),
                'sold_out': bool(extra.get('sold_out')),
            }
    for pid, fields in override.items():
        if pid not in catalog:
            continue
        if fields.get('_deleted'):
            del catalog[pid]
            continue
        for key, value in fields.items():
            if key not in OVERRIDABLE:
                continue
            catalog[pid][key] = _coerce_override(key, value)
    return catalog


def save_product_overrides(products):
    """Diff what the admin panel posted against git's data.js and keep only the
    fields that actually differ.

    Storing a diff rather than a snapshot is the whole point: a later PR can
    change a photo, a price or a description and the change shows up, instead of
    being shadowed forever by whatever the admin last had on screen. It also
    makes it impossible to lose a field the panel doesn't model — the old
    full-file save silently stripped `material` from every product."""
    repo = _parse_products_js(_repo_data_js())
    with _store_lock:
        store, overrides, extra, posted = load_store(), {}, [], set()
        for p in products:
            pid = str(p.get('id', '')).strip()
            if not pid:
                continue
            posted.add(pid)
            base = repo.get(pid)
            if base is None:      # added in the panel, not in git
                extra.append({k: p[k] for k in ('id',) + OVERRIDABLE if k in p})
                continue
            diff = {}
            for key in OVERRIDABLE:
                if key not in p:
                    continue
                value = _coerce_override(key, p[key])
                # None means "use my category's fee", which is the default for a
                # product git says nothing about — so it is not a change to store.
                if key == 'delivery_fee' and value is None:
                    continue
                if value != base.get(key):
                    diff[key] = value
            if diff:
                overrides[pid] = diff
        for pid in repo:
            if pid not in posted:
                overrides[pid] = {'_deleted': True}
        store['overrides']      = overrides
        store['extra_products'] = extra
        save_store()
    _page_cache.clear()
    return len(overrides) + len(extra)


def save_delivery_fees(fees):
    """Persist the admin's per-category delivery prices.

    Stores only the categories that actually differ from DELIVERY_FEE_DEFAULT,
    for the same reason product edits are stored as a diff: a later deploy that
    changes a default should show up, instead of being shadowed forever by
    whatever the panel last had on screen.
    """
    if not isinstance(fees, dict):
        return 0
    cleaned = {}
    for raw_key, raw_value in fees.items():
        key = str(raw_key or '').strip().lower()
        if not key:
            continue
        fee = _clean_fee(raw_value)
        if fee is None or fee == DELIVERY_FEE_DEFAULT.get(key):
            continue
        cleaned[key] = fee
    with _store_lock:
        store = load_store()
        store['delivery_fees'] = cleaned
        save_store()
    _page_cache.clear()
    return len(cleaned)


def sale_price(price, discount):
    """Mirror of salePrice() in js/cart.js — the two must round identically or
    the storefront and the charge disagree by a shekel."""
    price = int(price or 0)
    discount = int(discount or 0)
    if discount <= 0:
        return price
    return round(price * (1 - discount / 100))


def render_data_js():
    """js/data.js as served: the repo file verbatim, plus a patch block applying
    the admin's overrides.

    Appending rather than regenerating is deliberate. The admin panel models six
    fields; data.js also carries CATEGORY_ORDER, per-product `material` and the
    comments explaining both. Rewriting the file from the panel's model silently
    destroyed all of it."""
    src   = _repo_data_js()
    store = load_store()
    over  = {pid: {k: v for k, v in f.items() if k in OVERRIDABLE or k == '_deleted'}
             for pid, f in store.get('overrides', {}).items()}
    over  = {pid: f for pid, f in over.items() if f}
    extra = store.get('extra_products', [])
    patch = json.dumps(over, ensure_ascii=False)
    added = json.dumps(extra, ensure_ascii=False)
    # Always emitted, even with no product overrides at all: checkout.js prices
    # delivery from this, and a storefront quoting a different figure from the
    # one price_order charges is the one outcome worth extra bytes to avoid.
    fees  = json.dumps(delivery_fees(), ensure_ascii=False)
    # Here rather than in a file of its own, unlike popup.js: the cart drawer
    # is on every page that loads data.js, and it prices the deal from this.
    cfg   = pair_deal_config()
    deal  = json.dumps({'enabled': bool(cfg['enabled']), 'percent': int(cfg['percent']),
                        'groups': [list(g) for g in PAIR_DEAL_GROUPS]})
    # Code and headline only — never the rules. The summary still asks
    # /coupon/validate, and /payment/init prices it from scratch.
    auto  = auto_coupon()
    auto  = (json.dumps({'code': norm_code(auto['code']), 'label': auto_coupon_label(auto)},
                        ensure_ascii=False) if auto else 'null')
    return src + f'''
/* ── Admin overrides ──────────────────────────────────────────────────────────
   Applied by server.py from the persistent store (see STORE_PATH). Edited in
   /admin.html, never by hand — anything written here is regenerated on save. */
(function () {{
  var O = {patch};
  var EXTRA = {added};
  for (var i = PRODUCTS.length - 1; i >= 0; i--) {{
    var o = O[PRODUCTS[i].id];
    if (!o) continue;
    if (o._deleted) {{ PRODUCTS.splice(i, 1); continue; }}
    for (var k in o) if (k.charAt(0) !== '_') PRODUCTS[i][k] = o[k];
  }}
  for (var j = 0; j < EXTRA.length; j++) PRODUCTS.push(EXTRA[j]);
}})();

/* Delivery price per category, live from the store. checkout.js reads this in
   preference to its own built-in copy; the server charges from the same map. */
window.STEELO_DELIVERY_FEES = {fees};

/* The pair deal — a percentage off every second item within a group, no code
   needed. cart.js shows the saving from this; price_order charges from the
   same settings, and its figure is the one that counts. */
window.STEELO_PAIR_DEAL = {deal};

/* The coupon the owner set to apply by itself, or null. checkout.js tries it at
   the summary when no other code is pending, and cart.js says it is coming. */
window.STEELO_AUTO_COUPON = {auto};
'''


# ── Home page ─────────────────────────────────────────────────────────────────
# index.html is served with its running strip filled in from the admin's lines,
# so the page arrives with the right text rather than swapping it in after load.
# The region is marked the way build.py marks the product grid it injects.
_MARQUEE_RE      = _re.compile(r'<!--marquee:start-->.*?<!--marquee:end-->', _re.S)
MARQUEE_REPEATS  = 5     # must match the 20% shift in @keyframes marquee
MARQUEE_SECONDS  = 22    # the .marquee-track duration in styles.css
# Widths in characters of .mq text. Each line's padding and separator come to
# about 9; the set the CSS was tuned for is the default lines, measured the same
# way, so the defaults render exactly as the static copy in index.html does.
MARQUEE_LINE_PAD = 9
MARQUEE_SET      = sum(len(POPUP_DEFAULT[k]) + MARQUEE_LINE_PAD for k in MARQUEE_FIELDS)


def render_marquee(cfg=None):
    """The running strip's markup, or '' when all three lines are empty.

    styles.css moves the track by one of MARQUEE_REPEATS repeats every
    MARQUEE_SECONDS, which the original three lines were tuned for. Other lines
    change a repeat's width, and with it two things: a short line leaves the
    strip running half-empty, because the remaining repeats no longer span the
    screen, and any change alters the speed, since a wider repeat covers more
    ground in the same time. So each repeat holds the lines as many times as it
    takes to be at least as long as the original set, and the duration is scaled
    by the same width — the strip moves at its usual pace whatever it says."""
    cfg   = cfg or popup_config()
    lines = [str(cfg.get(k) or '').strip() for k in MARQUEE_FIELDS]
    lines = [l for l in lines if l]
    if not lines:
        return ''
    width = sum(len(l) + MARQUEE_LINE_PAD for l in lines)
    sets  = -(-MARQUEE_SET // width)                              # ceiling division
    unit  = ''.join(f'<span class="mq">{html_escape(l)}</span><span class="mq-sep">—</span>'
                    for l in lines) * sets
    secs  = round(MARQUEE_SECONDS * sets * width / MARQUEE_SET, 1)
    track = '\n        '.join([unit] * MARQUEE_REPEATS)
    return ('<div class="marquee" aria-hidden="true">\n'
            f'      <div class="marquee-track" style="animation-duration:{secs}s">\n'
            f'        {track}\n'
            '      </div>\n'
            '    </div>')


def rewrite_home_marquee(html):
    """index.html with the strip between its markers rendered from the store.
    The markers stay in place; the copy between them in the file is only ever
    what a page served straight off disk would show."""
    return _MARQUEE_RE.sub(
        lambda _: f'<!--marquee:start-->\n    {render_marquee()}\n    <!--marquee:end-->',
        html, count=1)


_POPUP_SRC_RE = _re.compile(r'(src="js/popup\.js\?v=)[^"]*(")')


def popup_js_version():
    """A short hash of popup.js as it would be served right now."""
    return hashlib.sha256(render_popup_js().encode('utf-8')).hexdigest()[:10]


def rewrite_popup_version(html, version):
    """Point the home page at popup.js by its contents. Cloudflare replaces the
    no-cache header on that file with a four-hour browser cache, so under a fixed
    ?v= a returning visitor kept the old popup long after it was changed or
    switched off. The page itself is never cached, so a new hash is seen at once."""
    return _POPUP_SRC_RE.sub(rf'\g<1>{version}\g<2>', html, count=1)


# ── Generated product pages ───────────────────────────────────────────────────
_PRODUCT_ROUTE = _re.compile(r'^/products/([A-Za-z0-9_-]+)/$')
_page_cache: dict = {}     # pid, or '/' for the home page → (key, html)


def rewrite_product_prices(html, product):
    """Refresh the three machine-readable prices build.py baked into a product
    page: the OG price meta, the Product JSON-LD offer, and STEELO_PRODUCT (which
    is what the Meta ViewContent event reports). All three must be the price
    actually being asked, not the pre-discount list price."""
    price = sale_price(product['price'], product['discount'])
    subs = (
        (r'(<meta property="product:price:amount" content=")\d+(")', rf'\g<1>{price}\g<2>'),
        (r'("priceCurrency":\s*"ILS",\s*"price":\s*)\d+',            rf'\g<1>{price}'),
        (r'(window\.STEELO_PRODUCT\s*=\s*\{[^\n]*?"price":\s*)\d+',   rf'\g<1>{price}'),
    )
    for pattern, repl in subs:
        html = _re.sub(pattern, repl, html)
    return html


_ADD_CART_RE = _re.compile(r'<button id="pdp-add-cart"[^>]*>.*?</button>', _re.S)
_BUY_NOW_RE  = _re.compile(r'\s*<button id="pdp-buy-now"[^>]*>.*?</button>', _re.S)
SOLD_OUT_BUTTON = (
    '<button id="pdp-add-cart" class="btn-primary" disabled aria-disabled="true" '
    'style="background:var(--sand-200);color:var(--ink-400);border:1px solid var(--sand-300);'
    'cursor:not-allowed;">אזל מהמלאי</button>')


def rewrite_sold_out(html, product):
    """A sold-out product's page: still there to be seen, with nothing to buy.

    Done here rather than in the browser so the page arrives without a working
    buy button to click before a script disables it, and so the JSON-LD Google
    reads says OutOfStock. build.py writes the buttons, so their markup is as
    regular as the prices rewrite_product_prices() relies on. Quick buy goes
    altogether — its click handler already returns when the button is absent."""
    if not product.get('sold_out'):
        return html
    html = html.replace('"availability": "https://schema.org/InStock"',
                        '"availability": "https://schema.org/OutOfStock"', 1)
    html = _ADD_CART_RE.sub(lambda _: SOLD_OUT_BUTTON, html, count=1)
    html = _BUY_NOW_RE.sub('', html, count=1)
    return html.replace('מיוצר בהזמנה — זמן אספקה 5-10 ימי עסקים.',
                        'הפריט אזל מהמלאי כרגע.', 1)


_LI_FEE_RE = _re.compile(
    r'(<li\b[^>]*\bdata-stl-cat="([^"]*)"[^>]*>)(.*?)(</li>)', _re.S)
_FEE_SPAN_RE = _re.compile(r'(<span\b[^>]*\bdata-stl-fee[^>]*>)(.*?)(</span>)', _re.S)


def stocked_categories():
    """Lowercased categories something is actually sold in. The internal test
    product is excluded, the same way build.py's is_public() excludes it."""
    return {(p.get('category') or '').lower()
            for pid, p in products_by_id().items() if pid != 'test'}


# ── Meta catalogue feed ───────────────────────────────────────────────────────
# /catalog.csv is the product feed Commerce Manager fetches on a schedule. It is
# rendered from products_by_id() on every request, so a price, sale or product
# changed in the admin reaches the catalogue on Meta's next fetch with nobody
# re-uploading a file. `id` must stay the product id: it is what the Pixel and
# CAPI send as content_ids, and Meta joins the two on it for dynamic ads.
SITE_URL = 'https://www.steelo-design.com'

CATALOG_FIELDS = ('id', 'title', 'description', 'availability', 'condition',
                  'price', 'sale_price', 'link', 'image_link',
                  'additional_image_link', 'brand', 'product_type')


def _feed_image(path):
    """Absolute URL for a product image, preferring a JPG twin of a WebP file.
    The storefront serves WebP; Meta's catalogue is only dependable with JPG or
    PNG, so main images have a .jpg committed beside them. An admin upload under
    /media/ has no twin and goes through as-is."""
    if not path:
        return ''
    if path.lower().endswith('.webp') and not path.startswith('/media/'):
        jpg = path[:-len('.webp')] + '.jpg'
        if os.path.exists(os.path.join(BASE_DIR, jpg.lstrip('/'))):
            path = jpg
    return SITE_URL + path if path.startswith('/') else path


def render_catalog_csv():
    """The Meta product feed as CSV text. No BOM — it would end up glued to the
    first header and Commerce Manager would no longer find an `id` column."""
    import csv, io
    buf = io.StringIO()
    out = csv.DictWriter(buf, fieldnames=CATALOG_FIELDS, lineterminator='\n')
    out.writeheader()
    for pid, p in products_by_id().items():
        if pid == 'test':
            continue
        price = int(p.get('price') or 0)
        sale  = sale_price(price, p.get('discount'))
        page  = os.path.join(BASE_DIR, 'products', pid, 'index.html')
        cat   = (p.get('category') or '').lower()
        imgs  = [_feed_image(i) for i in (p.get('images') or []) if i] or ['']
        out.writerow({
            'id':           pid,
            'title':        p.get('name') or pid,
            'description':  p.get('description') or p.get('name') or pid,
            # No stock count is tracked — everything is made to order — but the
            # owner can switch a product to sold out in the admin.
            'availability': 'out of stock' if p.get('sold_out') else 'in stock',
            'condition':    'new',
            'price':        f'{price:.2f} ILS',
            'sale_price':   f'{sale:.2f} ILS' if sale < price else '',
            'link':         f'{SITE_URL}/products/{pid}/' if os.path.exists(page) else SITE_URL + '/',
            'image_link':   imgs[0],
            # Meta takes up to 20 extras as one comma-separated field.
            'additional_image_link': ','.join(imgs[1:21]),
            'brand':        'Steelo',
            'product_type': CATEGORY_HE.get(cat, p.get('category') or ''),
        })
    return buf.getvalue()


def _fee_text(keys, fees, stocked=None):
    """Mirror of delivery_fee_text() in build.py — the two must render the same
    string, or a rewritten page would differ from a freshly built one.

    Several categories can share one accordion row; `stocked` keeps an unused
    category left at its default from adding a second figure to a row nobody can
    buy from.
    """
    live = [k for k in keys if k in stocked] if stocked else list(keys)
    seen = []
    for key in (live or keys):
        amt = int(fees.get(key, 0) or 0)
        if amt not in seen:
            seen.append(amt)
    return ' / '.join(f'₪{a}' for a in seen)


def rewrite_delivery_fees(html, product):
    """Refresh the delivery amounts build.py baked into the product page.

    Same problem as rewrite_product_prices: the accordion is written on a laptop
    at build time, so a price the owner changes in the admin panel would leave
    the page Google indexes quoting a figure checkout contradicts. Only the
    amounts inside data-stl-fee are touched — the Hebrew copy and the grouping
    stay where they belong, in build.py.

    A product with its own delivery amount also gets a line of its own, since
    that, not its category's price, is what this visitor will be charged.
    """
    fees    = delivery_fees()
    stocked = stocked_categories()

    def one_row(m):
        open_tag, cat_attr, body, close = m.groups()
        keys = [k.strip().lower() for k in cat_attr.split(',') if k.strip()]
        if not keys:
            return m.group(0)
        text = _fee_text(keys, fees, stocked)
        body = _FEE_SPAN_RE.sub(lambda f: f.group(1) + text + f.group(3), body, count=1)
        return open_tag + body + close

    html = _LI_FEE_RE.sub(one_row, html)

    own = _clean_fee((product or {}).get('delivery_fee'))
    if own is not None:
        row = ('<li style="font-weight:600;color:var(--ink);padding:0.3rem 0;">'
               'משלוח לפריט זה — <span dir="ltr">₪' + str(own) + '</span>'
               ' <span style="color:var(--ink-400);">✓</span></li>')
        html = html.replace('<ul data-stl-delivery>',
                            '<ul data-stl-delivery>' + row, 1)
    return html


# ── Order pricing ─────────────────────────────────────────────────────────────
def product_delivery_fee(product, fees=None):
    """Per-unit delivery for one product: its own amount when the admin set one,
    otherwise its category's. The single place this is decided, so the summary
    screen, the charged total and the product page cannot disagree.

    `delivery_fee` of 0 is free delivery for that product and must win over the
    category — hence the explicit None check rather than a falsy one.
    """
    if fees is None:
        fees = delivery_fees()
    own = _clean_fee((product or {}).get('delivery_fee'))
    if own is not None:
        return own
    return fees.get(((product or {}).get('category') or '').lower(), 0)


def compute_delivery_fee(order, lines=None):
    """Server-authoritative delivery fee. Pickup is free; shipping sums each
    item's own-or-category fee × quantity. Never trusts the client's number."""
    if order.get('delivery_method') == 'pickup':
        return 0
    if lines is None:
        lines = order_lines(order)
    return sum(line['delivery'] * line['qty'] for line in lines)


def order_lines(order):
    """The cart resolved against the catalogue: unit prices are the current sale
    prices from the store, not whatever the browser put in localStorage."""
    catalog = products_by_id()
    fees    = delivery_fees()
    lines   = []
    for item in order.get('items', []):
        pid = str(item.get('id') or '')
        qty = max(1, min(int(item.get('qty', 1) or 1), 99))
        p   = catalog.get(pid)
        if p:
            # `list_unit` is the pre-sale price. A non-stacking coupon is
            # measured against it, so "25% off" means 25% off the ticket price
            # rather than 25% off an already-reduced one.
            list_unit = int(p['price'])
            unit      = sale_price(list_unit, p['discount'])
            name, cat, dims = p['name'], p['category'], p['dimensions']
            ship      = product_delivery_fee(p, fees)
        else:
            # Unknown id (a product deleted mid-checkout): fall back to what the
            # browser sent rather than dropping a paid-for line from the order.
            unit = list_unit = int(item.get('price', 0) or 0)
            name, cat, dims = item.get('name', ''), item.get('category', ''), ''
            # No catalogue entry to read a per-product amount from, so this falls
            # back to the category the browser claimed — as the price above does.
            ship = fees.get((cat or '').lower(), 0)
        lines.append({'id': pid, 'qty': qty, 'unit': unit, 'list_unit': list_unit,
                      'name': name, 'category': cat, 'dimensions': dims,
                      'delivery': ship})
    return lines


def price_order(order, coupon_code=None):
    """The one authority on what an order costs.

    Returns subtotal / coupon discount / delivery / total, all computed here from
    the catalogue and the coupon store. /payment/init and /coupon/validate both
    go through it, so the number shown in the summary is the number charged.
    """
    lines    = order_lines(order)
    subtotal = sum(l['unit'] * l['qty'] for l in lines)
    delivery = compute_delivery_fee(order, lines)
    pair     = pair_deal_discount(lines)

    code = (coupon_code or '').strip().upper()
    # `subtotal` is the sale-price basis, and `coupon_discount` + `pair_discount`
    # the real reduction — build_purchase_data() divides by their sum to spread it
    # across invoice lines, so their meaning must not drift. Both are non-zero
    # only for a coupon that combines with the pair deal. The display_* pair is
    # what the summary screen shows, and it only differs for a non-stacking
    # coupon, which prices against the ticket price.
    result = {
        'lines': lines, 'subtotal': subtotal, 'delivery_fee': delivery,
        'coupon': '', 'coupon_discount': 0, 'coupon_label': '',
        'free_shipping': False, 'coupon_error': '', 'pair_discount': pair,
        'display_subtotal': subtotal, 'display_discount': pair, 'list_price_ids': [],
        'scope_note': '',
        'total': subtotal - pair + delivery,
    }
    if not code:
        return result

    # A coupon marked as combining is measured from what the pair
    # deal leaves to pay, the same way it is measured from a sale price: 20% off
    # the second item, then 10% off what remains.
    coupon   = find_coupon(code) or {}
    combines = bool(pair) and coupon_combines_with_pair(coupon)
    ok, discount, free_shipping, message, list_ids = evaluate_coupon(
        code, pair_adjusted_lines(lines) if combines else lines,
        subtotal, delivery, order, pair if combines else 0,
    )
    if not ok:
        result['coupon_error'] = message
        return result

    # Any other coupon and the pair deal never stack, for the same reason two
    # coupons cannot: one discount per order. A code takes the deal's place only
    # when it saves more, and one that doesn't is turned away with the message a
    # code gets when it loses to a sale — the shopper keeps the better of the two.
    if not combines:
        if pair and (delivery if free_shipping else discount) <= pair:
            result['coupon_error'] = _MSG['worse']
            return result
        pair = 0

    result['pair_discount']   = pair
    result['coupon']          = code
    result['coupon_discount'] = discount
    result['scope_note']      = coupon_scope_note(coupon)
    result['coupon_label']    = message
    result['free_shipping']   = free_shipping
    result['list_price_ids']  = list_ids
    result['delivery_fee']    = 0 if free_shipping else delivery
    result['total']           = max(subtotal - pair - discount, 0) + result['delivery_fee']

    # Re-express the same reduction against whatever the rows will be priced at,
    # so the summary always reconciles:
    #   display_subtotal − display_discount == subtotal − pair_discount − coupon_discount
    display_subtotal = sum((l['list_unit'] if l['id'] in list_ids else l['unit']) * l['qty']
                           for l in lines)
    result['display_subtotal'] = display_subtotal
    result['display_discount'] = display_subtotal - (subtotal - pair - discount)
    return result


def recalculate_total(order):
    """Kept for callers that only need the number. Prefer price_order()."""
    return price_order(order, order.get('coupon_code')).get('total', 0)


# ── Tranzila invoice lines ────────────────────────────────────────────────────
VAT_RATE = 1.18  # 18% Israeli VAT; listed prices are VAT-inclusive


def _invoice_line_name(line):
    """A meaningful invoice description: product name (+ dimensions when known),
    resolved server-side so it never depends on what the browser cart stored.

    Kept to Hebrew, ASCII and spaces: the label survives an encode/decode round
    trip through Tranzila's iframe and (for Apple Pay) their jQuery bridge, and
    exotic punctuation is the kind of thing that turns into mojibake on the way."""
    name  = (line.get('name') or line.get('id') or 'מוצר').strip()
    dims  = (line.get('dimensions') or '').strip()
    label = f'{name} - {dims}' if dims else name
    label = ''.join(ch for ch in label if ch.isprintable())
    return ' '.join(label.split())[:118]


def credit_fields(is_test=False, max_payments=None):
    """The cred_type / maxpay pair for one Tranzila transaction.

    cred_type '8' is תשלומים and '1' is a single payment. maxpay is the ceiling
    the customer chooses within, and Tranzila divides the sum itself — so
    npay/fpay/spay must NOT be sent alongside it, which their documentation is
    explicit about. Returned as a dict rather than set inline precisely so that
    rule is expressed in one place and can be asserted in a test.

    The ₪1 test product stays on a single payment: splitting it three ways is
    ₪0.33 a month, which the acquirer refuses, and that would break the cheap
    transaction the owner uses to check that payments work at all. No real
    product is affected — the least expensive is ₪450, which divides to ₪150.
    """
    payments = 1 if is_test else max(1, int(
        MAX_PAYMENTS if max_payments is None else max_payments))
    if payments <= 1:
        return {'cred_type': '1'}
    return {'cred_type': '8', 'maxpay': str(payments)}


def build_purchase_data(order, pricing=None):
    """Tranzila json_purchase_data (invoice line items), rawurlencoded.

    The return value is the encoded string, not raw JSON — that is Tranzila's
    contract: the field VALUE must already be rawurlencode()d, and the transport
    (POST form, or urlencode on the handshake call) then adds its own layer,
    which Tranzila peels off before rawurldecode()ing back to JSON. Sending raw
    JSON and relying on a single transport layer is what left the product
    description blank on every invoice. quote(safe='') is Python's rawurlencode:
    spaces become %20, never '+' — Tranzila rejects '+', and their Apple Pay
    bridge re-encodes the value with jQuery.param(), which emits '+' for spaces
    unless the value is already encoded.

    product_price is sent PRE-VAT (price / 1.18) because the account applies VAT;
    a rounding delta is absorbed on the last line so the post-VAT total matches
    the charged sum exactly (otherwise the invoice omits per-line amounts).

    A coupon or the pair deal is spread proportionally across the product lines
    rather than added as a negative line — Tranzila's invoicing rejects those,
    and the lines still have to reconcile to the charge. '' if there is nothing
    to invoice."""
    import urllib.parse
    if pricing is None:
        pricing = price_order(order, order.get('coupon_code'))
    subtotal = pricing['subtotal']
    discount = pricing['coupon_discount'] + pricing['pair_discount']
    ratio    = (subtotal - discount) / subtotal if subtotal > 0 else 1

    lines = []
    for line in pricing['lines']:
        lines.append({
            'product_name':     _invoice_line_name(line),
            'product_quantity': line['qty'],
            'product_price':    round(line['unit'] * ratio / VAT_RATE, 2),
        })
    fee = pricing['delivery_fee']
    if fee > 0:
        lines.append({
            'product_name':     'משלוח',
            'product_quantity': 1,
            'product_price':    round(fee / VAT_RATE, 2),
        })
    if not lines:
        return ''
    # Reconcile on the displayed (post-VAT) total the way an Israeli invoice
    # does: VAT is re-added per line and rounded per line, then summed. Adjust
    # the last line's pre-VAT price so Σ(round(price×qty×VAT)) equals the charge
    # exactly — otherwise Tranzila prints the products without per-line amounts.
    charged   = round(pricing.get('total', 0) or 0, 2)
    line_post = lambda l: round(l['product_price'] * l['product_quantity'] * VAT_RATE, 2)
    others    = round(sum(line_post(l) for l in lines[:-1]), 2)
    last      = lines[-1]
    last_post = round(charged - others, 2)
    last['product_price'] = round(last_post / VAT_RATE / last['product_quantity'], 2)
    raw = json.dumps(lines, separators=(',', ':'), ensure_ascii=False)
    return urllib.parse.quote(raw, safe='')  # rawurlencode, per Tranzila's spec


# ── Pair deal ─────────────────────────────────────────────────────────────────
# A percentage off every second item, applied without a code. Side tables and
# stools are what people buy in pairs — one either side of a bed or a sofa — so
# the cart offers the second one once the first is in. Pairs form only within a
# group: two side tables are a pair, a side table and a stool are not. 'nesting
# tables' sits with the side tables because the storefront shows both as שידות
# צד. Category matching folds case, since the catalogue holds 'STOOL' too.
#
# The groups are code; the switch and the percentage belong to the admin panel,
# stored as a diff against the default the same way the popup settings are.
PAIR_DEAL_GROUPS  = (('side table', 'nesting tables'), ('stool',))
PAIR_DEAL_DEFAULT = {'enabled': True, 'percent': 20}


def pair_deal_config():
    saved = load_store().get('pair_deal') or {}
    return {**PAIR_DEAL_DEFAULT, **saved}


def save_pair_deal(cfg):
    """Persist the panel's switch and percentage. Returns (ok, error)."""
    if not isinstance(cfg, dict):
        return False, 'Invalid pair deal settings'
    clean = {}
    if 'enabled' in cfg:
        clean['enabled'] = bool(cfg['enabled'])
    if 'percent' in cfg:
        try:
            pct = int(cfg['percent'])
        except (TypeError, ValueError):
            return False, 'Percentage must be a whole number'
        # Capped short of 100: that would make the second item free, which is a
        # giveaway rather than a pair deal, and nobody should get there by typo.
        if not 1 <= pct <= 90:
            return False, 'Percentage must be between 1 and 90'
        clean['percent'] = pct
    with _store_lock:
        store  = load_store()
        merged = dict(store.get('pair_deal') or {})
        for key, value in clean.items():
            if value == PAIR_DEAL_DEFAULT.get(key):
                merged.pop(key, None)
            else:
                merged[key] = value
        store['pair_deal'] = merged
        save_store()
    return True, ''


def _every_second_unit(lines):
    """(unit, list_unit) of every second single unit, dearest first.

    Single units rather than cart rows, so two identical tables make a pair just
    as two different ones do; ranked by what the shopper actually pays, so each
    pair gives up its cheaper half. The pair deal and the second_item coupon are
    the same mechanic with and without a code, and both rank through here."""
    units = sorted(((l['unit'], l['list_unit']) for l in lines
                    for _ in range(l['qty'])), reverse=True)
    return units[1::2]


def pair_deal_discount(lines, cfg=None):
    """Shekels off this cart under the pair deal; 0 while it is switched off.

    Each discounted unit is rounded on its own, in whole numbers, so that
    pairDiscount() in js/cart.js lands on exactly the same figure — the cart
    drawer shows the saving before the server has been asked anything."""
    cfg = cfg or pair_deal_config()
    if not cfg.get('enabled'):
        return 0
    pct = int(cfg.get('percent') or 0)
    total = 0
    for group in PAIR_DEAL_GROUPS:
        in_group = [l for l in lines if (l['category'] or '').lower() in group]
        total += sum((unit * pct + 50) // 100
                     for unit, _ in _every_second_unit(in_group))
    return total


def coupon_combines_with_pair(coupon):
    """Whether this coupon comes on top of the pair deal instead of replacing it.

    Only one the owner explicitly marked as combining in the admin panel: a coupon
    saved before that flag existed stacks with sales by default, but must not
    start stacking with the deal on its own. 'second_item' is the pair deal's own
    mechanic with a code, so the two together would discount the same unit twice.
    Free shipping has no such flag in the panel and keeps replacing the deal."""
    return (coupon.get('stackable') is True
            and coupon.get('type', 'percent') in ('percent', 'fixed', 'tiered'))


def pair_adjusted_lines(lines, cfg=None):
    """The cart with the pair deal already taken off the units it discounts.

    A row can hold both full-price and discounted units, so it is split in two.
    The result adds up to subtotal − pair_deal_discount() exactly, and lets a
    coupon limited to some products count only their share of the deal."""
    cfg = cfg or pair_deal_config()
    if not cfg.get('enabled'):
        return lines
    pct = int(cfg.get('percent') or 0)
    off = {}
    for group in PAIR_DEAL_GROUPS:
        units = [(l['unit'], l['list_unit'], i) for i, l in enumerate(lines)
                 if (l['category'] or '').lower() in group for _ in range(l['qty'])]
        for _, _, i in sorted(units, reverse=True)[1::2]:
            off[i] = off.get(i, 0) + 1
    out = []
    for i, l in enumerate(lines):
        n = off.get(i, 0)
        if l['qty'] > n:
            out.append({**l, 'qty': l['qty'] - n})
        if n:
            out.append({**l, 'qty': n, 'unit': l['unit'] - (l['unit'] * pct + 50) // 100})
    return out


# ── Coupons ───────────────────────────────────────────────────────────────────
# One coupon per order, always. `order['coupon_code']` is a single string rather
# than a list, so a second code can only ever replace the first — stacking is
# impossible by construction, not by a rule somebody has to remember.
#
# Every message here is customer-facing Hebrew and deliberately specific: a
# shopper who is told "code expired" stops retyping, a shopper told "invalid"
# tries four more times and then leaves.
# 'second_item' is "X% off every second item": units are ranked dearest first
# and every second one is discounted, so each pair gives up its cheaper half.
# 'tiered' is a percentage set by how many items are in the cart, applied to all
# of them: `tiers` = [15, 20, 25] is 15% off for one item, 20% off both items for
# two, and 25% off every item for three or more. Items are single units, so two
# of the same table count as two.
COUPON_TYPES = ('percent', 'fixed', 'free_shipping', 'second_item', 'tiered')
TIERED_MAX_TIERS = 10


def coupon_tiers(coupon):
    """The stored percentages of a tiered coupon, as floats; [] if none."""
    out = []
    for t in coupon.get('tiers') or []:
        try:
            out.append(float(t))
        except (TypeError, ValueError):
            pass
    return out


def tiered_percent(lines, tiers):
    """The percentage a tiered coupon gives this many items: one tier per item
    count, the last one covering every larger count. 0 for an empty cart."""
    count = sum(l['qty'] for l in lines)
    if not count or not tiers:
        return 0
    return tiers[min(count, len(tiers)) - 1]


def tiered_note(tiers):
    """Hebrew line for the checkout summary, e.g. 'פריט אחד: 15% · 2 פריטים:
    20% · 3 פריטים ומעלה: 25% — ההנחה חלה על כל הפריטים'."""
    if not tiers:
        return ''
    if len(tiers) == 1:
        return f'{tiers[0]:g}% הנחה על כל פריט'
    parts = []
    for i, pct in enumerate(tiers):
        n = i + 1
        label = 'פריט אחד' if n == 1 else f'{n} פריטים'
        if n == len(tiers):
            label += ' ומעלה'
        parts.append(f'{label}: {pct:g}%')
    return ' · '.join(parts) + ' — ההנחה חלה על כל הפריטים'

# Hebrew category labels for the customer-facing scope note. Mirror of
# CATEGORY_HE in build.py — kept in step by hand, the same way DELIVERY_FEE is
# mirrored across build.py, server.py and js/checkout.js. Several English
# categories deliberately share one Hebrew label, which is how the storefront
# already presents them.
CATEGORY_HE = {
    'coffee table':      'שולחנות סלון',
    'living room table': 'שולחנות סלון',
    'dining table':      'שולחנות אוכל',
    'side table':        'שידות צד',
    'nesting tables':    'שידות צד',
    'stool':             'מעמדי מגזינים',
}

_MSG = {
    'unknown':   'קוד קופון לא קיים',
    'inactive':  'הקופון אינו פעיל',
    'expired':   'פג תוקף הקופון',
    'early':     'הקופון עדיין לא פעיל',
    'exhausted': 'הקופון מוצה',
    'per_cust':  'כבר מימשת את הקופון הזה',
    'min':       'הקופון תקף מהזמנה של ₪{}',
    'items':     'הקופון לא תקף למוצרים שבעגלה',
    'zero':      'לא ניתן להשלים הזמנה בסכום 0 — צרו קשר',
    'worse':     'המבצע הקיים משתלם יותר מהקופון',
    'pair':      'הקופון חל בקנייה של 2 פריטים לפחות',
    'items_eq':  'הקופון תקף בקנייה של {} בדיוק',
    'items_min': 'הקופון תקף בקנייה של {} לפחות',
    'items_max': 'הקופון תקף בקנייה של עד {}',
}


def _il_now():
    """Now, in Israel. The container runs on UTC. tzdata is in requirements.txt
    so ZoneInfo works on an image without a system zone database; the fixed
    +3 is a last resort, an hour out in winter."""
    from datetime import datetime, timezone, timedelta
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo('Asia/Jerusalem'))
    except Exception:
        return datetime.now(timezone(timedelta(hours=3)))


def _il_today():
    """Today's date in Israel: an expiry of "30/09" has to mean end of the
    30th in Tel Aviv, not in Greenwich."""
    return _il_now().date()


def _as_date(value):
    """'2026-09-30' → date, or None. Anything unparseable is treated as unset,
    so a typo in the admin form can't silently disable a coupon."""
    if not value:
        return None
    try:
        from datetime import datetime
        return datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
    except Exception:
        return None


def norm_code(code):
    return _re.sub(r'\s+', '', str(code or '')).upper()


def norm_phone(phone):
    """Last 9 digits — matches 054-442-4206, +972554424206 and 0554424206."""
    digits = _re.sub(r'\D', '', str(phone or ''))
    return digits[-9:] if len(digits) >= 9 else digits


def norm_email(email):
    return str(email or '').strip().lower()


def find_coupon(code):
    code = norm_code(code)
    if not code:
        return None
    for c in load_store().get('coupons', []):
        if norm_code(c.get('code')) == code:
            return c
    return None


def coupon_used_count(code):
    """Counted from the redemption log rather than a stored counter, so the two
    can never disagree after a partial write."""
    code = norm_code(code)
    return sum(1 for r in load_store().get('redemptions', [])
               if norm_code(r.get('code')) == code)


def coupon_customer_uses(code, email, phone):
    code, email, phone = norm_code(code), norm_email(email), norm_phone(phone)
    uses = 0
    for r in load_store().get('redemptions', []):
        if norm_code(r.get('code')) != code:
            continue
        if (email and norm_email(r.get('email')) == email) or \
           (phone and norm_phone(r.get('phone')) == phone):
            uses += 1
    return uses


def coupon_scope_note(coupon):
    """Hebrew description of what a scoped coupon covers, for the checkout
    summary. Without it a shopper whose cart is only partly eligible sees a
    discount smaller than the headline percentage and no reason why."""
    ids  = coupon.get('applies_to') or []
    cats = coupon.get('applies_to_categories') or []
    # The second-item mechanic always needs saying: a shopper expecting 20% off
    # the whole cart would otherwise read the smaller discount as a mistake.
    mechanic = ''
    if coupon.get('type') == 'second_item':
        mechanic = f"{float(coupon.get('value') or 0):g}% הנחה על כל פריט שני (הזול מבין כל זוג)"
    elif coupon.get('type') == 'tiered':
        mechanic = tiered_note(coupon_tiers(coupon))
    if not ids and not cats:
        return mechanic
    if cats:
        # dict.fromkeys keeps declaration order while removing the duplicates
        # that arise because several categories share one Hebrew label.
        labels = list(dict.fromkeys(
            CATEGORY_HE.get(str(c).lower(), str(c)) for c in cats))
    else:
        catalog = products_by_id()
        labels = [catalog[i]['name'] for i in ids if i in catalog]
    if not labels:
        return mechanic
    scope = 'ההנחה חלה על ' + ', '.join(labels) + ' בלבד'
    return f'{mechanic} · {scope}' if mechanic else scope


def coupon_status(coupon):
    """The label the admin table shows. Order matters: an exhausted coupon that
    is also expired reads as expired, which is the more useful thing to know."""
    if not coupon.get('active', True):
        return 'paused'
    expires = _as_date(coupon.get('expires_at'))
    if expires and _il_today() > expires:
        return 'expired'
    starts = _as_date(coupon.get('starts_at'))
    if starts and _il_today() < starts:
        return 'scheduled'
    max_uses = coupon.get('max_uses')
    if max_uses and coupon_used_count(coupon.get('code')) >= int(max_uses):
        return 'exhausted'
    return 'active'


def evaluate_coupon(code, lines, subtotal, delivery, order, pair=0):
    """Validate a coupon against this cart and customer.

    Returns (ok, discount_amount, free_shipping, message, list_price_ids). On failure the
    message is the reason to show the shopper; on success it is the label for
    the summary row.

    `pair` is what the pair deal already took off `lines`, for a coupon that
    combines with it. `subtotal` stays before the deal either way, so the deal
    cannot push a cart below a coupon's minimum order.
    """
    coupon = find_coupon(code)
    if not coupon:
        return False, 0, False, _MSG['unknown'], []
    if not coupon.get('active', True):
        return False, 0, False, _MSG['inactive'], []

    today = _il_today()
    starts, expires = _as_date(coupon.get('starts_at')), _as_date(coupon.get('expires_at'))
    if starts and today < starts:
        return False, 0, False, _MSG['early'], []
    if expires and today > expires:
        return False, 0, False, _MSG['expired'], []

    max_uses = coupon.get('max_uses')
    if max_uses and coupon_used_count(coupon['code']) >= int(max_uses):
        return False, 0, False, _MSG['exhausted'], []

    per_customer = coupon.get('per_customer')
    if per_customer:
        used = coupon_customer_uses(coupon['code'], order.get('email'), order.get('phone'))
        if used >= int(per_customer):
            return False, 0, False, _MSG['per_cust'], []

    min_subtotal = int(coupon.get('min_subtotal') or 0)
    if min_subtotal and subtotal < min_subtotal:
        return False, 0, False, _MSG['min'].format(f'{min_subtotal:,}'), []

    # Scope is the union of the two lists; both empty means the whole cart.
    # Category matching is case-insensitive because the catalogue holds both
    # 'Stool' and 'STOOL' — the same reason CATEGORY_ORDER and the delivery-fee
    # lookups fold case.
    ids    = set(coupon.get('applies_to') or [])
    cats   = {str(c).lower() for c in (coupon.get('applies_to_categories') or [])}
    scoped = bool(ids or cats)
    in_scope = [l for l in lines
                if not scoped
                or l['id'] in ids
                or (l['category'] or '').lower() in cats]
    eligible      = sum(l['unit']      * l['qty'] for l in in_scope)   # sale prices
    eligible_list = sum(l['list_unit'] * l['qty'] for l in in_scope)   # ticket prices
    if scoped and eligible <= 0:
        return False, 0, False, _MSG['items'], []

    # Item-count window: lets the owner hand out a different code per cart
    # size (one code for a single item, another for two, another for three or
    # more). Counted in single units of the eligible items, so two of the same
    # table are two items.
    min_items = int(coupon.get('min_items') or 0)
    max_items = int(coupon.get('max_items') or 0)
    if min_items or max_items:
        count = sum(l['qty'] for l in in_scope)
        he = lambda n: 'פריט אחד' if n == 1 else f'{n} פריטים'
        if min_items and max_items and min_items == max_items and count != min_items:
            return False, 0, False, _MSG['items_eq'].format(he(min_items)), []
        if min_items and count < min_items:
            return False, 0, False, _MSG['items_min'].format(he(min_items)), []
        if max_items and count > max_items:
            return False, 0, False, _MSG['items_max'].format(he(max_items)), []

    ctype = coupon.get('type', 'percent')
    value = float(coupon.get('value') or 0)
    if ctype == 'free_shipping':
        # Shipping carries no sale price, so stacking is meaningless for it.
        return True, 0, True, norm_code(coupon['code']), []

    # Missing on coupons written before the flag existed. True keeps their
    # original behaviour rather than quietly making them stingier.
    stackable = coupon.get('stackable', True)

    # The two modes differ only in what the discount is measured from, so work
    # out the price the customer should land on and derive the discount:
    #
    #   stacks      → off what they'd otherwise pay, so 25% on top of a 10% sale
    #                 takes 32.5% off the ticket price.
    #   no stacking → the coupon *replaces* the sale. 25% means they pay 75% of
    #                 the ticket price, full stop; the sale they were already
    #                 getting is netted out of the discount.
    if ctype == 'second_item':
        discounted = _every_second_unit(in_scope)
        if not discounted:
            return False, 0, False, _MSG['pair'], []
        # Same stacking rule as below, applied to each discounted unit alone.
        # A unit whose sale already beats the coupon contributes nothing rather
        # than a negative amount that would eat into the other pairs.
        discount = 0
        for unit, list_unit in discounted:
            target    = (unit if stackable else list_unit) * (1 - value / 100)
            discount += max(0, unit - target)
        discount = int(round(discount))
    elif ctype == 'tiered':
        tiers = coupon_tiers(coupon)
        if not tiers:
            return False, 0, False, _MSG['inactive'], []
        # One percentage for the whole eligible cart, picked by its item count.
        # Applied per line with the same stacking rule as the second-item
        # coupon, so a line whose sale already beats it adds nothing rather
        # than eating into the others.
        pct = tiered_percent(in_scope, tiers)
        discount = 0
        for l in in_scope:
            target    = (l['unit'] if stackable else l['list_unit']) * (1 - pct / 100)
            discount += max(0, l['unit'] - target) * l['qty']
        discount = int(round(discount))
    else:
        base   = eligible if stackable else eligible_list
        target = base - round(value) if ctype == 'fixed' else base * (1 - value / 100)
        discount = int(round(eligible - target))

    # A non-stacking coupon weaker than the running sale would otherwise *raise*
    # the price. Nobody may end up worse off for entering a code.
    if discount <= 0:
        return False, 0, False, _MSG['worse'], []

    # Never eats into shipping, and never leaves a total Tranzila cannot charge.
    discount = max(0, min(discount, subtotal - pair))
    if subtotal - pair - discount + delivery < 1:
        return False, 0, False, _MSG['zero'], []

    # Which rows the summary should price at the ticket rate — empty when the
    # coupon stacks, since then the sale prices still stand. Also empty for a
    # second-item coupon: it reprices single units, and showing a whole row at
    # the ticket price would misstate the units it leaves alone.
    list_ids = [] if stackable or ctype in ('second_item', 'tiered') else [l['id'] for l in in_scope]
    return True, discount, False, norm_code(coupon['code']), list_ids


def redeem_coupon(order):
    """Record a redemption once the payment is confirmed.

    Deliberately not called at /payment/init: an abandoned checkout must not burn
    one of the "first 10 orders". Idempotent on order_id, because a single
    payment reaches us down several callback paths (see claim_purchase)."""
    code     = norm_code(order.get('coupon_code'))
    order_id = str(order.get('order_id') or '')
    if not code or not order_id:
        return False
    with _store_lock:
        store = load_store()
        for r in store['redemptions']:
            if str(r.get('order_id')) == order_id:
                return False
        store['redemptions'].append({
            'code':     code,
            'order_id': order_id,
            'email':    norm_email(order.get('email')),
            'phone':    norm_phone(order.get('phone')),
            'name':     order.get('name', ''),
            'amount':   order.get('coupon_discount', 0),
            'date':     order.get('date', ''),
        })
        save_store()
    print(f'  [Coupon] {code} redeemed on {order_id} '
          f'({coupon_used_count(code)} total)')
    return True


def coupons_for_admin():
    """Coupons plus the derived numbers the admin table needs. used_count is
    computed here rather than stored, so it is always the truth."""
    store = load_store()
    out   = []
    for c in store.get('coupons', []):
        code = norm_code(c.get('code'))
        out.append({
            **c,
            'code':        code,
            'used_count':  coupon_used_count(code),
            'status':      coupon_status(c),
            'redemptions': [r for r in store.get('redemptions', [])
                            if norm_code(r.get('code')) == code],
        })
    return out


def upsert_coupon(payload):
    """Create or update one coupon. Returns (ok, error)."""
    code = norm_code(payload.get('code'))
    if not code:
        return False, 'Coupon code is required'
    if not _re.match(r'^[A-Z0-9_-]{2,32}$', code):
        return False, 'Code must be 2-32 characters: A-Z, 0-9, - or _'

    ctype = payload.get('type', 'percent')
    if ctype not in COUPON_TYPES:
        return False, f'Unknown coupon type: {ctype}'

    value = float(payload.get('value') or 0)
    tiers = None
    if ctype == 'tiered':
        try:
            tiers = [float(t) for t in (payload.get('tiers') or [])
                     if str(t).strip() != '']
        except (TypeError, ValueError):
            return False, 'Each tier must be a number'
        if not tiers:
            return False, 'Add at least one tier'
        if len(tiers) > TIERED_MAX_TIERS:
            return False, f'At most {TIERED_MAX_TIERS} tiers'
        if not all(0 < t <= 90 for t in tiers):
            return False, 'Each tier must be between 1 and 90%'
        # `value` mirrors the first tier, so anything that only reads `value`
        # still sees a sensible number.
        value = tiers[0]
    if ctype in ('percent', 'second_item') and not (0 < value <= 100):
        return False, 'Percentage must be between 1 and 100'
    if ctype == 'fixed' and value <= 0:
        return False, 'Fixed amount must be above 0'

    # Validated here rather than left to fail silently at checkout: an unknown id
    # or category would create a coupon that matches nothing and simply looks
    # broken to whoever was given it.
    catalog    = products_by_id()
    known_cats = {(p.get('category') or '').lower() for p in catalog.values()}
    ids  = [str(i).strip() for i in (payload.get('applies_to') or []) if str(i).strip()]
    cats = [str(c).strip().lower() for c in (payload.get('applies_to_categories') or [])
            if str(c).strip()]
    unknown = [i for i in ids if i not in catalog] + [c for c in cats if c not in known_cats]
    if unknown:
        return False, f'Unknown product or category: {", ".join(unknown[:3])}'

    n_or_none = lambda v: int(v) if str(v or '').strip() not in ('', '0', 'None') else None
    try:
        min_items = n_or_none(payload.get('min_items'))
        max_items = n_or_none(payload.get('max_items'))
    except (TypeError, ValueError):
        return False, 'Item counts must be whole numbers'
    if (min_items is not None and min_items < 1) or (max_items is not None and max_items < 1):
        return False, 'Item counts must be 1 or more'
    if min_items and max_items and min_items > max_items:
        return False, 'Min items cannot be above max items'

    with _store_lock:
        store    = load_store()
        existing = next((c for c in store['coupons'] if norm_code(c.get('code')) == code), None)
        record   = existing or {'created_at': _il_today().isoformat()}
        record.update({
            'code':         code,
            'type':         ctype,
            'value':        value,
            'tiers':        tiers,
            'active':       bool(payload.get('active', True)),
            'max_uses':     n_or_none(payload.get('max_uses')),
            'per_customer': n_or_none(payload.get('per_customer')),
            'min_subtotal': int(payload.get('min_subtotal') or 0),
            'min_items':    min_items,
            'max_items':    max_items,
            # False = "ללא כפל מבצעים": the coupon replaces any running sale
            # rather than compounding with it.
            'stackable':    bool(payload.get('stackable', False)),
            'starts_at':    (payload.get('starts_at') or '')[:10] or None,
            'expires_at':   (payload.get('expires_at') or '')[:10] or None,
            'applies_to':            ids or None,
            'applies_to_categories': cats or None,
            'note':         str(payload.get('note') or '')[:200],
            # Applied at checkout without being typed — see auto_coupon().
            'auto_apply':   bool(payload.get('auto_apply', False)),
        })
        if record['auto_apply']:
            # One at a time: an order takes a single coupon, so a second
            # automatic code could only ever displace the first.
            for c in store['coupons']:
                if c is not record:
                    c['auto_apply'] = False
        if not existing:
            store['coupons'].append(record)
        save_store()
    return True, ''


def auto_coupon():
    """The coupon the storefront applies without a code being typed, or None.

    Only while it is live: a paused, expired or used-up code drops out of
    data.js on the next page load instead of being tried and refused."""
    for c in load_store().get('coupons', []):
        if c.get('auto_apply') and coupon_status(c) == 'active':
            return c
    return None


def auto_coupon_label(coupon):
    """Short Hebrew headline for the cart drawer, e.g. '15% הנחה'. The exact
    figure for the cart is left to the summary, where the server prices it."""
    ctype = coupon.get('type', 'percent')
    value = float(coupon.get('value') or 0)
    if ctype == 'free_shipping':
        return 'משלוח חינם'
    if ctype == 'fixed':
        return f'₪{value:,.0f} הנחה'
    if ctype == 'second_item':
        return f'{value:g}% הנחה על הפריט השני'
    if ctype == 'tiered':
        tiers = coupon_tiers(coupon)
        return f'עד {max(tiers):g}% הנחה' if tiers else ''
    return f'{value:g}% הנחה'


def set_coupon_active(code, active):
    """Pause or resume a coupon. Saves immediately — "cancel at any time" has to
    mean the next checkout, not the next time somebody presses Save."""
    with _store_lock:
        coupon = find_coupon(code)
        if not coupon:
            return False, 'Coupon not found'
        coupon['active'] = bool(active)
        save_store()
    return True, ''


def delete_coupon(code):
    """Remove a coupon. Its redemptions stay in the log — they are the record of
    real orders, and deleting them would rewrite history."""
    code = norm_code(code)
    with _store_lock:
        store  = load_store()
        before = len(store['coupons'])
        store['coupons'] = [c for c in store['coupons']
                            if norm_code(c.get('code')) != code]
        if len(store['coupons']) == before:
            return False, 'Coupon not found'
        save_store()
    return True, ''



# ── HTTP handler ──────────────────────────────────────────────────────────────
class Handler(SimpleHTTPRequestHandler):

    # ── Cache policy ─────────────────────────────────────────────────────────
    # Sending no Cache-Control at all makes browsers, proxies and the Railway
    # edge fall back to *heuristic* caching off Last-Modified — which is how a
    # stale homepage (old product count, missing product cards) can keep being
    # served, and crawled, long after a deploy. So be explicit:
    #   HTML           → always revalidate; 304s off Last-Modified keep it cheap
    #   ?v=… assets    → immutable for a year (the URL changes when they change)
    #   everything else→ short TTL, so a replaced image can't stick around
    def _cache_control_for(self, path):
        route, _, query = path.partition('?')
        route = route.partition('#')[0]
        last = route.rsplit('/', 1)[-1]
        # Generated from an env var, not a file on disk: short TTL so the pixel
        # ID can be changed in Railway and take effect without a deploy, and
        # without ever becoming immutable the way a ?v= asset would.
        if route == '/meta/pixel.js':
            return 'public, max-age=300'
        # Rendered from the store, so their contents change whenever the admin
        # sets a discount or edits the popup — they must never be treated as
        # immutable ?v= assets, and popup.js is loaded with a ?v= that would
        # otherwise match the year-long rule below and freeze it. All are small
        # enough that revalidating on every fetch costs a 304 and nothing else.
        # The catalogue feed is in here so Meta never fetches a stale price.
        if route in ('/js/data.js', '/js/popup.js', '/catalog.csv'):
            return 'no-cache, must-revalidate'
        # Uploaded images. The filename carries a hash of the bytes, so a new
        # picture is a new URL and there is never anything stale to revalidate.
        if route.startswith('/media/'):
            return 'public, max-age=31536000, immutable'
        if route.endswith('/') or last.endswith('.html') or '.' not in last:
            return 'no-cache, must-revalidate'
        if re.search(r'(^|&)v=', query):
            return 'public, max-age=31536000, immutable'
        return 'public, max-age=86400'

    def end_headers(self):
        if not getattr(self, '_cache_hdr_sent', False):
            self._cache_hdr_sent = True
            self.send_header('Cache-Control', self._cache_control_for(self.path))
        super().end_headers()

    def send_response(self, *args, **kwargs):
        # New response on this connection — allow a fresh Cache-Control header.
        self._cache_hdr_sent = False
        super().send_response(*args, **kwargs)

    def guess_type(self, path):
        """Tag text responses as UTF-8 — the storefront is Hebrew, and a bare
        `text/html` leaves the encoding to the client to guess."""
        ctype = super().guess_type(path)
        base = ctype.split(';', 1)[0].strip()
        if base in ('text/html', 'text/css', 'text/plain', 'text/javascript',
                    'application/javascript', 'application/xml', 'text/xml',
                    'application/json'):
            return base + '; charset=utf-8'
        return ctype

    def _client_ip(self):
        """The visitor's IP, not Railway's edge proxy.

        address_string() returns whatever opened the socket, which in
        production is always the proxy — sending that to Meta as
        client_ip_address would give every customer the same address and
        quietly wreck match quality.
        """
        fwd = self.headers.get('X-Forwarded-For', '')
        if fwd:
            return fwd.split(',')[0].strip()
        return self.address_string()

    def _serve_meta_pixel(self):
        """The Meta Pixel base snippet, with the ID injected from the env.

        Served rather than committed so META_PIXEL_ID lives in Railway instead
        of in the HTML — build.py runs on a laptop, so a build-time env var
        could never reach production. With the var unset this is an empty file
        and the site simply has no pixel.
        """
        if meta_capi.PIXEL_ID:
            body = (
                "!function(f,b,e,v,n,t,s)\n"
                "{if(f.fbq)return;n=f.fbq=function(){n.callMethod?\n"
                "n.callMethod.apply(n,arguments):n.queue.push(arguments)};\n"
                "if(!f._fbq)f._fbq=n;n.push=n;n.loaded=!0;n.version='2.0';\n"
                "n.queue=[];t=b.createElement(e);t.async=!0;\n"
                "t.src=v;s=b.getElementsByTagName(e)[0];\n"
                "s.parentNode.insertBefore(t,s)}(window,document,'script',\n"
                "'https://connect.facebook.net/en_US/fbevents.js');\n"
                f"fbq('init', {json.dumps(meta_capi.PIXEL_ID)});\n"
                # PageView is the highest-volume event on the site, and without
                # an eventID every one of them counts against Meta's "browser
                # events with an Event ID" coverage. No server twin — CAPI
                # PageView is noise — the id exists so the event is well-formed.
                "window.STEELO_PV_ID = 'pv-' + Date.now().toString(36) + '-' +\n"
                "  Math.random().toString(36).slice(2, 10);\n"
                "if (window.STEELO_CONSENT !== false)\n"
                "  fbq('track', 'PageView', {}, { eventID: window.STEELO_PV_ID });\n"
            )
        else:
            body = '/* Meta Pixel disabled — META_PIXEL_ID not set */\n'
        raw = body.encode('utf-8')
        self._send_body(raw, 'application/javascript; charset=utf-8')

    def _send_body(self, raw, ctype, status=200):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _serve_data_js(self):
        """js/data.js, rendered from the store rather than read off disk — the
        disk copy is whatever git last deployed and knows nothing about the
        discounts the owner set in the admin."""
        raw = render_data_js().encode('utf-8')
        self._send_body(raw, 'application/javascript; charset=utf-8')

    def _serve_popup_js(self):
        """window.STEELO_POPUP — the home-page popup, as the admin left it."""
        self._send_body(render_popup_js().encode('utf-8'),
                        'application/javascript; charset=utf-8')

    def _serve_media(self, route):
        """An admin-uploaded image off the volume.

        Cached hard and for a long time on purpose: the filename carries a hash
        of the bytes, so a different picture is a different URL and there is
        nothing stale to revalidate.
        """
        path = media_path(route[len('/media/'):])
        if not path:
            self.send_error(404, 'Not found')
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = {'.jpg': 'image/jpeg', '.png': 'image/png',
                 '.webp': 'image/webp'}.get(ext, 'application/octet-stream')
        try:
            with open(path, 'rb') as f:
                raw = f.read()
        except OSError:
            self.send_error(404, 'Not found')
            return
        # Cache-Control comes from _cache_control_for, the one place that policy
        # lives — setting it here too produced two conflicting headers.
        self._send_body(raw, ctype)

    def _handle_admin_popup(self, raw):
        """POST /admin/popup — save the popup settings.

        Answers with the stored config rather than an acknowledgement, so the
        panel shows what was actually kept: save_popup_config drops anything
        equal to the defaults and rejects values it will not store.
        """
        try:
            cfg = json.loads(raw or b'{}')
            self._json(200, {'ok': True, 'popup': save_popup_config(cfg)})
        except Exception as e:
            self._json(500, {'ok': False, 'error': str(e)})

    def _handle_admin_popup_image(self, raw):
        """POST /admin/popup/image — one uploaded image, as a base64 data URL.

        A data URL rather than a multipart form so there is no multipart parser
        to write and get wrong; the panel reads the file with FileReader.
        """
        try:
            data = json.loads(raw or b'{}')
            url  = save_media(data.get('filename'), data.get('data_url'))
            self._json(200, {'ok': True, 'url': url})
        except ValueError as e:
            # Somebody picked the wrong file — their message, not a stack trace.
            self._json(400, {'ok': False, 'error': str(e)})
        except Exception as e:
            self._json(500, {'ok': False, 'error': str(e)})

    def _serve_home(self):
        """index.html with the running strip filled in from the Popup page.
        Cached like the product pages, on the store revision and the file's
        mtime, so a save in the panel shows on the very next load. The popup's
        version is in the key too: its end date passes without a save."""
        path   = os.path.join(BASE_DIR, 'index.html')
        popup  = popup_js_version()
        key    = ('/', store_rev(), os.path.getmtime(path), popup)
        cached = _page_cache.get('/')
        if cached and cached[0] == key:
            html = cached[1]
        else:
            with open(path, encoding='utf-8') as f:
                html = rewrite_popup_version(rewrite_home_marquee(f.read()), popup)
            _page_cache['/'] = (key, html)
        self._send_body(html.encode('utf-8'), 'text/html; charset=utf-8')

    def _serve_product_page(self, route):
        """A generated product page with its machine-readable prices refreshed.

        build.py bakes the price into <meta product:price:amount>, the Product
        JSON-LD and window.STEELO_PRODUCT at build time, on a laptop. Left alone,
        a sale would leave the pages Google actually indexes advertising a price
        the cart contradicts. The visible price needs no help here — it is
        rendered from PRODUCTS by fmtPrice(), same as the grid."""
        pid  = _PRODUCT_ROUTE.match(route).group(1)
        prod = products_by_id().get(pid)
        path = os.path.join(BASE_DIR, 'products', pid, 'index.html')
        if not prod or not os.path.exists(path):
            return super().do_GET()

        key    = (pid, store_rev(), os.path.getmtime(path))
        cached = _page_cache.get(pid)
        if cached and cached[0] == key:
            html = cached[1]
        else:
            with open(path, encoding='utf-8') as f:
                html = rewrite_product_prices(f.read(), prod)
            html = rewrite_delivery_fees(html, prod)
            html = rewrite_sold_out(html, prod)
            _page_cache[pid] = (key, html)
        self._send_body(html.encode('utf-8'), 'text/html; charset=utf-8')

    # ── Coupons ──────────────────────────────────────────────────────────────
    def _handle_admin_coupons_get(self):
        if not check_admin_token(self):
            self._json(401, {'ok': False, 'error': 'Unauthorised'})
            return
        self._json(200, {
            'ok': True,
            'coupons':   coupons_for_admin(),
            'pair_deal': pair_deal_config(),
            'products':  [{'id': p['id'], 'name': p['name'],
                           'category': p.get('category', '')}
                          for p in products_by_id().values()],
        })

    def _handle_admin_coupons_post(self, raw):
        """Coupons save on their own, not behind the products "Save Changes"
        button: pausing a code has to take effect at the next checkout, not the
        next time somebody remembers to press Save."""
        try:
            data   = json.loads(raw or b'{}')
            action = data.get('action', 'save')
            if action == 'save':
                ok, err = upsert_coupon(data.get('coupon') or {})
            elif action == 'toggle':
                ok, err = set_coupon_active(data.get('code'), data.get('active'))
            elif action == 'delete':
                ok, err = delete_coupon(data.get('code'))
            elif action == 'pair_deal':
                ok, err = save_pair_deal(data.get('pair_deal') or {})
            else:
                ok, err = False, f'Unknown action: {action}'
            self._json(200 if ok else 400,
                       {'ok': ok, 'error': err, 'coupons': coupons_for_admin(),
                        'pair_deal': pair_deal_config()})
        except Exception as e:
            self._json(500, {'ok': False, 'error': str(e)})

    def _handle_coupon_validate(self, raw, ip):
        """Live feedback for the checkout field. Advisory only — /payment/init
        re-validates from scratch, so a forged reply here changes nothing about
        what gets charged."""
        if not rate_check(ip, 'coupon', COUPON_LIMIT):
            self._json(429, {'ok': False, 'error': 'יותר מדי ניסיונות. נסו שוב בעוד דקה'})
            return
        try:
            data    = json.loads(raw or b'{}')
            pricing = price_order(data, data.get('coupon_code'))
            if pricing['coupon_error']:
                self._json(200, {'ok': False, 'error': pricing['coupon_error']})
                return
            self._json(200, {
                'ok':            True,
                'code':          pricing['coupon'],
                # Everything off the items; pair_discount is the part of it that
                # is the pair deal, non-zero only when the coupon combines.
                'discount':      pricing['coupon_discount'] + pricing['pair_discount'],
                'pair_discount': pricing['pair_discount'],
                'free_shipping': pricing['free_shipping'],
                'subtotal':      pricing['subtotal'],
                'delivery_fee':  pricing['delivery_fee'],
                'total':         pricing['total'],
                # What the summary renders. Equal to the pair above unless the
                # coupon replaces a sale, in which case rows price at the ticket
                # price so a "25% off" code visibly takes 25% off.
                'display_subtotal': pricing['display_subtotal'],
                'display_discount': pricing['display_discount'],
                'list_price_ids':   pricing['list_price_ids'],
                'scope_note':       pricing['scope_note'],
            })
        except Exception as e:
            print(f'  [Coupon] validate failed: {e}')
            self._json(400, {'ok': False, 'error': 'קוד קופון לא קיים'})

    # ── Meta events ──────────────────────────────────────────────────────────
    def _handle_meta_event(self, raw, ip):
        """POST /meta/event — the browser reporting a Pixel event it just fired.

        Two jobs. For every event it records the id in the local ledger, which is
        what lets us measure deduplication ourselves instead of waiting on
        Events Manager's 7-28 day window. For AddToCart it also sends the CAPI
        twin *with the same id*, so ad-blocked visitors stop being invisible for
        the event campaigns optimise on.

        The server-twin list is a strict allow-list: this endpoint is public, and
        without one it would be a way to inject arbitrary conversions into the
        ad account. Purchase and InitiateCheckout are absent on purpose — their
        server copies are sent from the payment path, where the order is real.
        """
        self.send_response(204)
        self.send_header('Content-Length', '0')
        self._cors()
        self.end_headers()

        if not rate_check(ip, 'meta', META_EVENT_LIMIT):
            return
        if analytics.is_bot(self.headers.get('User-Agent', '')):
            return
        try:
            data     = json.loads(raw or b'{}')
            name     = str(data.get('event', ''))[:40]
            event_id = str(data.get('event_id', ''))[:100]
            if not name or not event_id or name not in META_KNOWN_EVENTS:
                return

            # `fired` is false when the Pixel was blocked. The CAPI twin below
            # still goes out — that is the point — but the ledger must not claim
            # a browser event that never reached Meta, or the coverage figures
            # would flatter themselves.
            if data.get('fired'):
                analytics.log_meta_event(name, event_id, 'browser', 'fired')

            if name not in META_SERVER_TWIN:
                return

            # Priced from the catalogue, never from the beacon. The browser is
            # trusted for *which* products and how many, not for what they cost —
            # otherwise this public endpoint would let anyone report a
            # million-shekel conversion into the ad account. order_lines() is the
            # same helper checkout prices real orders with.
            items = data.get('items')
            if not items:
                pid = str(data.get('content_id', ''))[:64]
                items = [{'id': pid, 'qty': 1}] if pid else []
            lines = order_lines({'items': items[:50]})
            value = sum(l['unit'] * l['qty'] for l in lines) + float(data.get('fee') or 0)

            # No email or phone exists this early, so fbp/fbc plus IP and user
            # agent are the only matching signals. Lower match quality than
            # Purchase, which is expected for an anonymous browsing event.
            user_data = meta_capi.build_user_data(
                {}, fbp=str(data.get('fbp') or '')[:200],
                    fbc=str(data.get('fbc') or '')[:400],
                    ip=self._client_ip(),
                    ua=self.headers.get('User-Agent', '')[:500],
            )
            meta_capi.send_event(
                name,
                event_id=event_id,
                user_data=user_data,
                custom_data={
                    'currency':     meta_capi.CURRENCY,
                    'value':        value,
                    'content_type': 'product',
                    'content_ids':  [l['id'] for l in lines],
                    'contents':     [{'id': l['id'], 'quantity': l['qty'],
                                      'item_price': l['unit']} for l in lines],
                    'num_items':    sum(l['qty'] for l in lines),
                },
                event_source_url=str(data.get('url') or '')[:400] or None,
            )
        except Exception as e:
            print(f'  [Meta] /meta/event rejected: {e}')

    def _handle_meta_coverage(self):
        if not check_admin_token(self):
            self._json(401, {'ok': False, 'error': 'Unauthorised'})
            return
        import urllib.parse
        params = urllib.parse.parse_qs(self.path.partition('?')[2])
        try:
            days = max(1, min(int(params.get('days', ['7'])[0]), 90))
        except ValueError:
            days = 7
        self._json(200, analytics.meta_coverage(days))

    # ── Analytics ────────────────────────────────────────────────────────────
    def _handle_analytics_beacon(self, raw, ip):
        """POST /a — one funnel stage from the browser.

        Public by necessity, so it trusts nothing: stage names are allow-listed,
        the two server-recorded stages are refused outright (otherwise anyone
        could award themselves a purchase), every field is length-capped in
        analytics._clean, and bots are dropped on the user agent.

        Always answers 204, even on rejection. A beacon is fire-and-forget; there
        is nobody to tell, and an error status would only invite probing.
        """
        self.send_response(204)
        self.send_header('Content-Length', '0')
        self._cors()
        self.end_headers()

        if not rate_check(ip, 'analytics', ANALYTICS_LIMIT):
            return
        if analytics.is_bot(self.headers.get('User-Agent', '')):
            return
        try:
            data  = json.loads(raw or b'{}')
            stage = str(data.get('stage', ''))
            if stage not in analytics.BROWSER_STAGES:
                return
            analytics.record(
                stage,
                visitor=data.get('visitor', ''),
                session=data.get('session', ''),
                source=data.get('source', 'direct'),
                campaign=data.get('campaign', ''),
                device=analytics.device_class(self.headers.get('User-Agent', '')),
            )
        except Exception as e:
            print(f'  [Analytics] beacon rejected: {e}')

    def _handle_lead(self, raw, ip):
        """POST /lead — someone finished the checkout details step.

        This is the abandoned-cart capture. It fires when the customer clicks
        through from details to the order summary, which is the first moment
        their name, email and phone exist and have been validated — and, unlike
        /payment/init, it fires whether or not they ever go on to pay.

        Public, so it trusts nothing: the honeypot and the bot filter come
        first, contact details must pass the same regexes an order does, and
        every field is length-capped in build_lead.

        Answers 204 before touching Sheets, and does the write on a background
        thread. The server is a single-threaded HTTPServer, so a synchronous
        round-trip here would stall every other visitor for the second or so it
        takes — and stall this customer on their way to the summary screen.
        """
        self.send_response(204)
        self.send_header('Content-Length', '0')
        self._cors()
        self.end_headers()

        if not rate_check(ip, 'lead', LEAD_LIMIT):
            return
        if analytics.is_bot(self.headers.get('User-Agent', '')):
            return
        try:
            data = json.loads(raw or b'{}')
            # Honeypot: a real customer never sees this field, so anything in it
            # came from a bot filling every input on the form.
            if str(data.get('website', '')).strip():
                return
            lead = build_lead(data)
            if not lead:
                return
            # The hidden 'test' product goes to its own tab, mirroring the
            # orders_test / marketing_test split, so the owner's own test runs
            # never land in the real win-back list.
            tab = 'leads_test' if _is_test_order(data) else 'leads'

            def _save():
                # get_sheets_service() can itself go out to the network, so it
                # belongs on this side of the thread boundary too.
                service = get_sheets_service()
                if not service:
                    print(f'  [Sheets] Not configured — lead {lead["email"]} logged to console only.')
                    return
                upsert_lead_row(service, lead, tab=tab)

            threading.Thread(target=_save, daemon=True).start()
        except Exception as e:
            print(f'  [Lead] beacon rejected: {e}')

    def _handle_analytics_report(self):
        if not check_admin_token(self):
            self._json(401, {'ok': False, 'error': 'Unauthorised'})
            return
        import urllib.parse
        params = urllib.parse.parse_qs(self.path.partition('?')[2])
        grain  = (params.get('granularity', ['day'])[0] or 'day')
        try:
            days = max(1, min(int(params.get('days', ['30'])[0]), 730))
        except ValueError:
            days = 30
        self._json(200, analytics.report(grain, days))

    def _handle_analytics_exclude(self, raw):
        """Flag or unflag the owner's own device, so their browsing stops
        skewing a funnel that currently sees very little traffic."""
        if not check_admin_token(self):
            self._json(401, {'ok': False, 'error': 'Unauthorised'})
            return
        try:
            data = json.loads(raw or b'{}')
            ok = analytics.set_excluded(data.get('visitor', ''),
                                        bool(data.get('excluded', True)))
            self._json(200 if ok else 400, {'ok': ok})
        except Exception as e:
            self._json(500, {'ok': False, 'error': str(e)})

    def do_GET(self):
        route = self.path.partition('?')[0]
        if route == '/meta/pixel.js':
            self._serve_meta_pixel()
        elif route == '/js/data.js':
            self._serve_data_js()
        elif route == '/js/popup.js':
            self._serve_popup_js()
        elif route == '/catalog.csv':
            self._send_body(render_catalog_csv().encode('utf-8'), 'text/csv; charset=utf-8')
        elif route.startswith('/media/'):
            self._serve_media(route)
        elif route == '/admin/coupons':
            self._handle_admin_coupons_get()
        elif route == '/admin/analytics':
            self._handle_analytics_report()
        elif route == '/admin/meta':
            self._handle_meta_coverage()
        elif _PRODUCT_ROUTE.match(route):
            self._serve_product_page(route)
        elif route in ('/', '/index.html'):
            # Tranzila may redirect to /?payment=success via dashboard URL — the
            # same order save the fallback below does for any other path.
            if 'payment=success' in self.path:
                self._try_save_from_query()
            self._serve_home()
        elif self.path.startswith('/payment/confirm'):
            self._handle_payment_confirm()
        elif self.path.startswith('/payment-result'):
            self._handle_payment_result()
        elif self.path.startswith('/payment-success'):
            self._handle_payment_success_redirect()
        elif self.path.startswith('/payment-fail'):
            self._handle_payment_fail_redirect()
        elif self.path.startswith('/debug/sheets'):
            self._debug_sheets()
        else:
            # Tranzila may redirect to /?payment=success via dashboard URL — save order here too
            if 'payment=success' in self.path:
                self._try_save_from_query()
            super().do_GET()

    def _try_save_from_query(self):
        import urllib.parse
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        order_id = (params.get('order_id', ['']) or params.get('Order_ID', ['']))[0]
        print(f'  [PaymentQuery] order_id={order_id or "(none)"} path={self.path}')
        # The fallback for a missing id lives in _save_order_from_params now, so
        # every approved-payment path guesses the same way — and refuses to
        # guess when more than one order is in flight. This one used to take the
        # last pending order unconditionally, which could mark the wrong one.
        self._save_order_from_params(params, order_id)

    def _debug_sheets(self):
        try:
            service = get_sheets_service()
            if not service:
                creds_set = bool(os.environ.get('GOOGLE_CREDENTIALS_JSON'))
                self._json(200, {'ok': False, 'sheets': False,
                    'GOOGLE_CREDENTIALS_JSON': creds_set,
                    'SHEET_ID': bool(SHEET_ID),
                    'pending_orders': list(_pending_orders.keys())})
                return
            result = service.spreadsheets().values().get(
                spreadsheetId=SHEET_ID, range='orders!A1:A3'
            ).execute()
            self._json(200, {'ok': True, 'sheets': True,
                'rows': result.get('values', []),
                'pending_orders': list(_pending_orders.keys())})
        except Exception as e:
            self._json(500, {'ok': False, 'error': str(e),
                'pending_orders': list(_pending_orders.keys())})

    def _handle_payment_confirm(self):
        import urllib.parse
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        order_id   = params.get('order_id',  [''])[0]
        response   = params.get('Response',  [''])[0]
        conf_code  = params.get('ConfirmationCode', [''])[0]

        order = _pending_orders.pop(order_id, None)
        if not order:
            self._json(404, {'ok': False, 'error': 'Order not found or already processed'})
            return

        if response == '000' and conf_code:
            order['payment_ref'] = conf_code
            service = get_sheets_service()
            if service:
                # Marks the row /payment/init already wrote, rather than
                # appending a second one. This path fires from the browser on
                # the thank-you page, normally after Tranzila's own redirect has
                # popped the order — so it usually 404s above and never gets
                # here. When it does (a second Railway instance still holding
                # the order), appending put the same order in the sheet twice,
                # once 'Pending Payment' and once 'New'.
                if not mark_order_paid(service, order_id, payment_ref=conf_code):
                    # No row to mark means /payment/init never managed to write
                    # one, so the order would otherwise be lost entirely.
                    order['status_override'] = ORDER_STATUS_PAID
                    append_order_to_sheet(service, order)
                    del order['status_override']
            else:
                print(f'  [Sheets] Not configured — order {order_id} logged to console only.')
                print(f'  [Order] {json.dumps(order, ensure_ascii=False, indent=2)}')
            print(f'  [Payment] Confirmed {order_id} — conf {conf_code}')
            redeem_coupon(order)
            self._fire_purchase(order_id, order)
            self._json(200, {'ok': True, 'order_id': order_id, 'conf': conf_code})
        else:
            print(f'  [Payment] Failed confirm for {order_id} — Response={response}')
            self._json(400, {'ok': False, 'error': f'Payment not confirmed (Response={response})'})

    def _handle_payment_result(self):
        """Legacy /payment-result handler — still live, not dead code: the
        Tranzila terminal's own dashboard is configured with this URL and uses
        it in preference to the success_url/fail_url we pass per transaction.

        Tranzila appends its whole result payload to that URL, which already
        ends in `?status=…`, so everything arrives double-encoded *inside* the
        `status` value. The old test — `'success' in status` — matched on any
        substring, and that blob always contains
        `success_url=…/payment-result?status=success`. A genuinely DECLINED
        card (Response=141, Amex on an acquirer that doesn't take it) was
        therefore treated as paid: marked Paid in the sheet, redirected to the
        thank-you page, and reported to Meta as a Purchase.

        So decide on Tranzila's numeric Response code, which is unambiguous:
        '000' is the only approval. The unpacked payload also carries the real
        Order_ID, so the order no longer has to be guessed from the pending
        list.
        """
        import urllib.parse
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        # Unpack the payload Tranzila buried inside `status`.
        status = (params.get('status') or [''])[0]
        if '=' in status:
            for key, val in urllib.parse.parse_qs(status).items():
                params.setdefault(key, val)
            status = status.split('&', 1)[0]

        response = (params.get('Response') or [''])[0].strip()
        order_id = (params.get('Order_ID') or params.get('order_id') or [''])[0]

        # A Response code, when present, is authoritative. Only fall back to
        # the `status` word when Tranzila sent no code at all.
        if response:
            approved = response == '000'
        else:
            approved = status.strip().lower() == 'success'

        print(f'  [PaymentResult/legacy] approved={approved} '
              f'Response={response or "(none)"} order={order_id or "(none)"}')

        if approved:
            self._save_order_from_params(params, order_id)
            redirect_url = f'/?payment=success&order_id={urllib.parse.quote(order_id)}'
        else:
            redirect_url = '/?payment=fail'
        self._redirect(redirect_url)

    def _handle_payment_success_redirect(self):
        """Tranzila GET-redirects here on successful payment."""
        import urllib.parse
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        order_id  = (params.get('Order_ID', None) or params.get('order_id', ['']))[0]
        response  = params.get('Response',         [''])[0]
        conf_code = params.get('ConfirmationCode', [''])[0]
        print(f'  [PaymentSuccess] order={order_id} response={response} conf={conf_code} path={self.path}')
        self._save_order_from_params(params, order_id)
        self._frame_bust(f'/?payment=success&order_id={urllib.parse.quote(order_id)}')

    def _handle_payment_fail_redirect(self):
        """Tranzila GET-redirects here on a failed or cancelled payment.

        Records the decline against the order. This used to do nothing but log,
        and fail_url carried no order_id to record it against — so a declined
        card was indistinguishable in the sheet from a customer who wandered
        off, and both sat at 'Pending Payment' for ever. Declines (issuer
        refusals, 3-D Secure drop-outs) are a routine outcome here, not an edge
        case.

        The order stays in _pending_orders: a decline is not the end of the
        attempt, and the customer may put in another card.
        """
        import urllib.parse
        params   = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        order_id = (params.get('order_id') or params.get('Order_ID') or [''])[0]
        response = (params.get('Response') or [''])[0].strip()
        print(f'  [PaymentFail] order={order_id or "(none)"} '
              f'Response={response or "(none)"} path={self.path}')
        if order_id:
            service = get_sheets_service()
            if service:
                # Tranzila's code goes in Payment Ref, so a decline can be held
                # up against their report the same way an approval can.
                mark_order_status(service, order_id, ORDER_STATUS_FAILED,
                                  payment_ref=f'Response {response}' if response else '')
        self._frame_bust('/?payment=fail')

    def _resolve_order_id(self, order_id):
        """The order a payment result belongs to, when the callback did not say.

        The legacy /payment-result route reads Order_ID out of a payload
        Tranzila nests inside a query parameter, and the terminal's dashboard
        uses that route in preference to the success_url we pass per
        transaction. When that id is missing, marking Paid used to search the
        sheet for '' — finding nothing, logging 'not found', and leaving a row
        that was genuinely paid sitting at 'Pending Payment' for ever. Money in,
        no record.

        Falling back to the one order waiting on this instance is the same
        guess /?payment=success has always made. It is only a guess, so say so
        loudly in the log; and only take it when exactly one order is pending,
        because with two in flight a guess could mark the wrong one paid.
        """
        if order_id:
            return order_id
        pending = list(_pending_orders.keys())
        if len(pending) == 1:
            print(f'  [Payment] ⚠ Result carried no Order_ID — falling back to '
                  f'the single pending order {pending[0]}')
            return pending[0]
        print(f'  [Payment] ⚠ APPROVED PAYMENT WITH NO ORDER_ID and '
              f'{len(pending)} pending — cannot mark any row Paid. '
              f'Reconcile this one against Tranzila by hand.')
        return ''

    def _save_order_from_params(self, params, order_id):
        order_id = self._resolve_order_id(order_id)
        order = _pending_orders.pop(order_id, None)
        # Tranzila's own reference, so the row can be held up against their
        # report — the sheet used to carry no trace of it.
        conf = ((params.get('ConfirmationCode') or params.get('confirmationcode')
                 or [''])[0] or '').strip()
        print(f'  [Sheets] Payment confirmed for {order_id or "(unknown)"} — marking Paid')
        service = get_sheets_service()
        if service:
            marked = mark_order_paid(service, order_id, payment_ref=conf)
            if not marked:
                print(f'  [Sheets] ⚠ Could not mark {order_id or "(unknown)"} Paid — '
                      f'the row is still showing as unpaid. Check it by hand.')
            # Close the loop on their lead so a customer who came back and paid
            # drops out of the win-back list. By email when the order is still
            # in memory; otherwise by Order ID, stamped on the row at
            # /payment/init — `order` is often None here, popped by an earlier
            # callback. Which tab it lives in is unknowable without the order,
            # hence trying both — the miss is one cheap read against a tab that
            # usually has few rows.
            _tabs = (['leads_test'] if _is_test_order(order) else
                     ['leads'] if order else ['leads', 'leads_test'])
            _email = (order or {}).get('email', '')

            def _close_lead():
                for _tab in _tabs:
                    if mark_lead_status(service, 'Purchased', email=_email,
                                        order_id=order_id, tab=_tab):
                        return

            threading.Thread(target=_close_lead, daemon=True).start()
        # Counted here, not at /payment/init: an abandoned checkout must not burn
        # one of a "first 10 orders" coupon. Idempotent on order_id, because a
        # single payment reaches us down several of these callback paths.
        redeem_coupon(order or {})
        self._fire_purchase(order_id, order)
        if order:
            send_receipt_email(order)

    def _fire_purchase(self, order_id, order):
        """Report a completed purchase to Meta — at most once per order.

        Only ever called from a path where the payment actually succeeded;
        /payment-fail deliberately has no route here.

        `order` can be None when the in-memory entry has already been popped by
        an earlier path, or when a Railway restart (or a second instance — see
        the note in _handle_payment_init) lost it. There is then no value or
        item list to report, so the server stays quiet and the browser's own
        Purchase event carries the order on its own. That redundancy is the
        reason both sides send this event.
        """
        if not claim_purchase(order_id):
            return

        # The funnel's purchase step. Sitting behind claim_purchase means it is
        # counted exactly once no matter which callback path got here first.
        # When the in-memory order is gone the buyer can't be tied to their
        # earlier browsing, but the sale still happened and must still show up,
        # so it is recorded against a stand-in id.
        analytics.record(
            'purchase',
            visitor=(order or {}).get('visitor_id') or f'unknown-{order_id}',
            source=(order or {}).get('visitor_source', 'direct'),
            order_id=order_id,
            value=(order or {}).get('total') or 0,
        )

        if not order:
            print(f'  [Meta] Purchase {order_id} — no order in memory, '
                  f'leaving it to the browser pixel')
            return

        contents, ids = meta_capi.contents_from_items(order.get('items'))
        user_data = meta_capi.build_user_data(
            order,
            fbp=order.get('meta_fbp'),
            fbc=order.get('meta_fbc'),
            ip=order.get('meta_ip'),
            ua=order.get('meta_ua'),
        )
        meta_capi.send_event(
            'Purchase',
            # The order ID is the event ID on both sides. Both arrive at it
            # independently — the browser reads it out of the redirect URL —
            # so nothing has to be handed between them for Meta to dedupe.
            event_id=order_id,
            user_data=user_data,
            custom_data={
                'currency':     meta_capi.CURRENCY,
                'value':        float(order.get('total') or 0),
                'content_type': 'product',
                'content_ids':  ids,
                'contents':     contents,
                'num_items':    sum(c['quantity'] for c in contents),
                'order_id':     order_id,
            },
            event_source_url=f'{meta_capi.SITE}/?payment=success&order_id={order_id}',
        )

    def _redirect(self, location):
        self.send_response(302)
        self.send_header('Location', location)
        self.send_header('Content-Length', '0')
        self._cors()
        self.end_headers()

    def _frame_bust(self, location):
        """Navigate the TOP window to `location`.

        Tranzila redirects the embedded payment iframe to our success/fail URL,
        which is same-origin with the parent, so we can drive window.top to break
        out of the iframe. If this page is loaded top-level (redirect fallback),
        window.top === window and it just navigates normally.
        """
        js_url = json.dumps(location)  # safely quoted JS string literal
        safe   = location.replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
        body = (
            '<!doctype html><html lang="he"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>...</title></head>'
            '<body style="margin:0;background:#F5F0EB;">'
            '<script>(function(){var u=' + js_url + ';'
            'try{(window.top||window).location.replace(u);}catch(e){window.location.replace(u);}})();</script>'
            '<noscript><a href="' + safe + '">המשך</a></noscript>'
            '</body></html>'
        ).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_POST(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
        except ValueError:
            length = 0
        limit = MAX_BODY_UPLOAD if self.path == '/admin/popup/image' else MAX_BODY
        if length > limit:
            # Answered without reading the body, so the unread bytes would
            # desync a keep-alive connection — hang up instead.
            self.close_connection = True
            self._json(413, {'ok': False, 'error': 'Request too large'})
            return
        raw    = self.rfile.read(length)
        ip     = self.address_string()

        # ── Admin login ──────────────────────────────────────────────────────
        if self.path == '/admin/login':
            try:
                data = json.loads(raw)
                pw   = data.get('password', '')
                if hashlib.sha256(pw.encode()).hexdigest() == ADMIN_TOKEN:
                    self._json(200, {'ok': True, 'token': ADMIN_TOKEN})
                else:
                    self._json(401, {'ok': False, 'error': 'Incorrect password'})
            except Exception as e:
                self._json(400, {'ok': False, 'error': str(e)})

        # ── Admin token check ────────────────────────────────────────────────
        # The admin page used to test its token by POSTing an empty array to
        # /admin/save, which happily serialised an empty catalogue over data.js.
        # Verifying deserves its own endpoint that cannot write anything.
        elif self.path == '/admin/verify':
            self._json(200 if check_admin_token(self) else 401,
                       {'ok': check_admin_token(self)})

        # ── Admin save (requires token) ───────────────────────────────────
        elif self.path == '/admin/save':
            if not check_admin_token(self):
                self._json(401, {'ok': False, 'error': 'Unauthorised'})
                return
            try:
                payload  = json.loads(raw)
                is_dict  = isinstance(payload, dict)
                products = payload.get('products', []) if is_dict else payload
                if not products:
                    self._json(400, {'ok': False,
                                     'error': 'Refusing to save an empty catalogue'})
                    return
                count = save_product_overrides(products)
                # Category delivery prices ride along with the products save,
                # because the panel edits both behind one Save Changes button.
                # Absent (the old bare-array payload) leaves them untouched.
                fees = save_delivery_fees(payload['delivery_fees']) \
                    if is_dict and isinstance(payload.get('delivery_fees'), dict) else None
                self._json(200, {'ok': True, 'count': len(products),
                                 'changed': count, 'fees': fees,
                                 'delivery_fees': delivery_fees()})
            except Exception as e:
                self._json(500, {'ok': False, 'error': str(e)})

        # ── Coupons (requires token) ─────────────────────────────────────────
        elif self.path == '/admin/coupons':
            if not check_admin_token(self):
                self._json(401, {'ok': False, 'error': 'Unauthorised'})
                return
            self._handle_admin_coupons_post(raw)

        # ── Home-page popup (requires token) ────────────────────────────────
        # Saves on its own, not behind the products "Save Changes" button:
        # switching the popup off should not mean re-posting the catalogue.
        elif self.path == '/admin/popup':
            if not check_admin_token(self):
                self._json(401, {'ok': False, 'error': 'Unauthorised'})
                return
            self._handle_admin_popup(raw)

        elif self.path == '/admin/popup/image':
            if not check_admin_token(self):
                self._json(401, {'ok': False, 'error': 'Unauthorised'})
                return
            self._handle_admin_popup_image(raw)

        # ── Coupon validation (public, for the checkout UI) ──────────────────
        elif self.path == '/coupon/validate':
            self._handle_coupon_validate(raw, ip)

        # ── Funnel analytics ─────────────────────────────────────────────────
        elif self.path == '/a':
            self._handle_analytics_beacon(raw, ip)

        elif self.path == '/lead':
            self._handle_lead(raw, ip)

        elif self.path == '/admin/analytics/exclude':
            self._handle_analytics_exclude(raw)

        elif self.path == '/meta/event':
            self._handle_meta_event(raw, ip)

        elif self.path == '/payment/init':
            self._handle_payment_init(raw, ip)

        elif self.path == '/payment/charge':
            if not rate_check(ip):
                print(f'  [Rate] Payment blocked for {ip}')
                self._json(429, {'ok': False, 'error': 'Too many attempts. Please wait a minute.'})
                return
            try:
                data = json.loads(raw)
                # ⚠️  Never log card_number, cvv, or expiry
                amount     = float(data.get('amount', 0))
                order_ref  = data.get('order_id', '')
                print(f'  [Payment] Charging ₪{amount} for order {order_ref}')
                ok, tx_id, err = charge_tranzila(
                    amount_ils  = amount,
                    card_number = data.get('card_number', ''),
                    expiry_mmyy = data.get('expiry', ''),
                    cvv         = data.get('cvv', ''),
                    cardholder  = data.get('cardholder', ''),
                    email       = data.get('email', ''),
                    order_id    = order_ref,
                )
                if ok:
                    self._json(200, {'ok': True, 'transaction_id': tx_id})
                else:
                    self._json(402, {'ok': False, 'error': err or 'Payment declined'})
            except Exception as e:
                print(f'  [Payment] Error: {e}')
                self._json(500, {'ok': False, 'error': str(e)})

        elif self.path == '/order':
            try:
                order    = json.loads(raw)
                order_id = order.get('order_id', 'unknown')

                # Honeypot check — bots fill hidden fields
                if order.get('website', '').strip():
                    print(f'  [Order] Honeypot triggered from {ip} — rejected')
                    self._json(400, {'ok': False, 'error': 'Invalid submission'})
                    return

                # Server-side validation
                valid, err_msg = validate_order(order)
                if not valid:
                    print(f'  [Order] Validation failed: {err_msg}')
                    self._json(400, {'ok': False, 'error': err_msg})
                    return

                # Server-side total recalculation (prevents client price tampering)
                verified_total = recalculate_total(order)
                if verified_total != order.get('total', 0):
                    print(f'  [Order] Total mismatch — client: ₪{order.get("total")}, server: ₪{verified_total}. Using server total.')
                    order['total'] = verified_total

                print(f'  [Order] Received {order_id} — {order.get("name")} — ₪{order.get("total")}')

                sheet_ok = False
                service  = get_sheets_service()
                if service:
                    sheet_ok = append_order_to_sheet(service, order)
                else:
                    print('  [Sheets] Not configured — order logged to console only.')
                    print(f'  [Order] {json.dumps(order, ensure_ascii=False, indent=2)}')

                self._json(200, {'ok': True, 'order_id': order_id, 'sheet': sheet_ok})
            except Exception as e:
                print(f'  [Order] Error: {e}')
                self._json(500, {'ok': False, 'error': str(e)})

        # Apple Pay (Tranzila's bridge) POSTs to the success/fail URL instead of
        # GET-redirecting like the card flow — route it through the same handlers
        # so the customer lands on the confirmation screen (not a raw JSON page).
        elif self.path.startswith('/payment-success'):
            self._handle_payment_success_redirect()

        elif self.path.startswith('/payment-fail'):
            self._handle_payment_fail_redirect()

        else:
            # Return 200 for any unhandled POST (e.g. Tranzila server-to-server notification)
            print(f'  [POST] Unhandled: {self.path}')
            self._json(200, {'ok': True})

    def _handle_payment_init(self, raw, ip):
        if not rate_check(ip):
            self._json(429, {'ok': False, 'error': 'Too many attempts. Please wait a minute.'})
            return
        try:
            import urllib.parse
            order = json.loads(raw)

            if order.get('website', '').strip():
                self._json(400, {'ok': False, 'error': 'Invalid submission'})
                return

            valid, err = validate_order(order)
            if not valid:
                self._json(400, {'ok': False, 'error': err})
                return

            # Server-authoritative amount: sale prices from the store, delivery
            # fee by category, coupon re-validated from scratch. Whatever the
            # browser claimed the total was is discarded.
            claimed = order.get('coupon_code')
            pricing = price_order(order, claimed)
            order['delivery_fee']    = pricing['delivery_fee']
            order['coupon_code']     = pricing['coupon']
            order['coupon_discount'] = pricing['coupon_discount']
            order['pair_discount']   = pricing['pair_discount']
            order['total']           = pricing['total']

            # The coupon passed in the summary but not here — it was paused, or
            # someone else just took the last of a limited run. Send the customer
            # back rather than quietly charging a total they never agreed to.
            if claimed and pricing['coupon_error']:
                print(f'  [Coupon] {norm_code(claimed)} rejected at init: '
                      f'{pricing["coupon_error"]}')
                self._json(400, {'ok': False, 'coupon_removed': True,
                                 'error': pricing['coupon_error']})
                return

            now = __import__('datetime').datetime.now()
            order.setdefault('date', now.strftime('%d/%m/%Y %H:%M'))

            order_id = order.get('order_id', '')
            if not order_id:
                self._json(400, {'ok': False, 'error': 'Missing order_id'})
                return

            # Meta match signals, captured here because this is the last
            # request we know comes from the customer's own browser. The
            # post-payment callbacks can arrive from Tranzila's servers (the
            # Apple Pay bridge POSTs to us), where the IP and user agent would
            # be Tranzila's, not the buyer's.
            order['meta_fbp'] = str(order.get('meta_fbp') or '')[:200]
            order['meta_fbc'] = str(order.get('meta_fbc') or '')[:400]
            order['meta_ip']  = self._client_ip()
            order['meta_ua']  = self.headers.get('User-Agent', '')[:500]
            # Belong to the checkout events, not to the purchase, so neither is
            # kept on the order.
            order.pop('meta_event_id', None)
            api_event_id = str(order.pop('meta_api_event_id', '') or '')[:100]

            _pending_orders[order_id] = order

            # AddPaymentInfo — the customer has committed to paying. This is the
            # moment the server-side InitiateCheckout used to be sent from, which
            # was the coverage bug: the browser fires InitiateCheckout when the
            # modal opens, so everyone who abandoned before this point left a
            # browser event with no server twin. InitiateCheckout's CAPI copy now
            # goes out from /meta/event at modal-open time instead, and this
            # step reports what it actually is.
            #
            # Worth keeping as its own event because it is the best-matched one
            # on the site: by now the customer has typed name, email, phone, city
            # and postcode, so build_user_data sends a full set of hashed
            # identifiers rather than just cookies.
            #
            # Sent before the Tranzila handshake, because the customer has
            # already reached payment by this point. Reporting it after the
            # handshake would silently lose the signal whenever Tranzila is
            # down — exactly when the funnel data matters most.
            #
            # Sent whether or not the browser managed to fire its own copy, so
            # the ad-blocked case CAPI exists for is still counted. The fallback
            # id is derived from the order rather than random, so a retried
            # /payment/init can't produce two uncorrelated events.
            _contents, _ids = meta_capi.contents_from_items(order.get('items'))
            meta_capi.send_event(
                'AddPaymentInfo',
                event_id=api_event_id or f'api-{order_id}',
                user_data=meta_capi.build_user_data(
                    order, fbp=order['meta_fbp'], fbc=order['meta_fbc'],
                    ip=order['meta_ip'], ua=order['meta_ua'],
                ),
                custom_data={
                    'currency':     meta_capi.CURRENCY,
                    'value':        float(order['total']),
                    'content_type': 'product',
                    'content_ids':  _ids,
                    'contents':     _contents,
                    'num_items':    sum(c['quantity'] for c in _contents),
                },
            )

            # Internal test orders (the hidden 'test' product) go to separate
            # tabs so the real orders/marketing data stays clean.
            is_test = _is_test_order(order)
            orders_tab = 'orders_test' if is_test else 'orders'
            mkt_tab    = 'marketing_test' if is_test else 'marketing'
            leads_tab  = 'leads_test' if is_test else 'leads'

            # Save immediately to Sheets as "Pending Payment" so we never lose order data
            # (Railway may run multiple instances; _pending_orders is not shared across them)
            try:
                service = get_sheets_service()
                if service:
                    order['status_override'] = 'TEST' if is_test else ORDER_STATUS_PENDING
                    append_order_to_sheet(service, order, tab=orders_tab)
                    del order['status_override']
                    print(f'  [Sheets] Order {order_id} saved → {orders_tab}')
                    # Add the customer to the marketing list (records consent flags).
                    try:
                        append_marketing_row(service, order, tab=mkt_tab)
                    except Exception as _me:
                        print(f'  [Sheets] Marketing save failed: {_me}')
                    # Move their lead on from Abandoned and stamp the Order ID,
                    # which is what lets the purchase callback find this row
                    # later — by then the email is usually gone with the popped
                    # _pending_orders entry. Backgrounded: this path already
                    # holds the customer at a spinner waiting for Tranzila, and
                    # a lead is never worth adding to that wait.
                    threading.Thread(
                        target=mark_lead_status,
                        args=(service, 'Reached payment'),
                        kwargs={'email': order.get('email', ''),
                                'order_id': order_id, 'tab': leads_tab},
                        daemon=True,
                    ).start()
            except Exception as _se:
                print(f'  [Sheets] Pre-save failed: {_se}')

            import urllib.request as _req, urllib.error as _uerr

            tranzila_pw = TRANZILA_PASSWORD
            if not tranzila_pw:
                raise Exception('TRANZILA_PASSWORD not configured in Railway')

            # Itemized-invoice data must be part of the transaction definition
            # (the handshake), not just the iframe display URL — otherwise the
            # invoicing module ignores it and prints a default, unnamed line.
            purchase_data = build_purchase_data(order, pricing)

            # Step 1: get handshake token from Tranzila
            hw_data = {
                'supplier':   TRANZILA_TERMINAL,
                'sum':        f"{order['total']:.2f}",
                'TranzilaPW': tranzila_pw,
            }
            if purchase_data:
                hw_data['u71'] = '1'                             # enable itemized invoice
                hw_data['json_purchase_data'] = purchase_data
            # quote_via=quote → spaces encode as %20 (not +), per Tranzila's spec
            hw_qs = urllib.parse.urlencode(hw_data, quote_via=urllib.parse.quote)
            try:
                hw_resp = _req.urlopen(
                    f'{TRANZILA_HANDSHAKE_URL}?{hw_qs}', timeout=10
                ).read().decode()
            except _uerr.HTTPError as e:
                hw_resp = e.read().decode()
                raise Exception(f'Tranzila handshake HTTP {e.code}: {hw_resp[:300]}')
            except Exception as e:
                raise Exception(f'Tranzila handshake request failed: {e}')
            print(f'  [Tranzila] Handshake raw response: {hw_resp[:200]}')
            # Response is plain text: "thtk=abc123" or JSON
            thtk = ''
            if hw_resp.startswith('{'):
                thtk = json.loads(hw_resp).get('thtk', '')
            else:
                for part in hw_resp.replace('\n', '&').split('&'):
                    if part.startswith('thtk='):
                        thtk = part.split('=', 1)[1].strip()
            if not thtk:
                raise Exception(f'No thtk in response: {hw_resp[:300]}')

            # Step 2: build the payment-page fields. The browser POSTs these into
            # the iframe rather than loading them as a query string — Tranzila
            # require POST for json_purchase_data because a browser will happily
            # re-decode a URL and change the encoding on the way.
            base_site = 'https://www.steelo-design.com'

            iframe_fields = {
                'sum':         f"{order['total']:.2f}",
                'thtk':        thtk,
                'new_process': '1',
                'currency':    '1',
                'contact':     order.get('name', ''),
                'email':       order.get('email', ''),
                'phone':       order.get('phone', ''),
                'Order_ID':    order_id,
                'success_url': f'{base_site}/payment-success?order_id={order_id}',
                'fail_url':    f'{base_site}/payment-fail?order_id={order_id}',
                # Instalments belong here, in the iframe fields — the opposite of
                # the json_purchase_data lesson above, which had to move *into*
                # the handshake to be read at all. The handshake exists only to
                # fix the amount and prove the transaction is ours.
                **credit_fields(is_test=is_test),
            }
            if purchase_data:
                iframe_fields['u71'] = '1'                       # enable itemized invoice
                iframe_fields['json_purchase_data'] = purchase_data
            # GET fallback, for a browser still running a cached checkout.js
            # that doesn't know how to POST. urlencode adds the second layer the
            # pre-encoded value expects, so this form is spec-correct too — POST
            # is preferred only because a browser can rewrite a URL in transit.
            # quote_via=quote → spaces encode as %20 (not +), per Tranzila's spec
            iframe_params = urllib.parse.urlencode(iframe_fields, quote_via=urllib.parse.quote)
            iframe_url = f'{TRANZILA_IFRAME_BASE}?{iframe_params}'
            print(f'  [Payment] Init {order_id} — ₪{order["total"]} — handshake OK')
            # Recorded here rather than from the browser: this is the point the
            # payment page actually exists, and a server-side record survives ad
            # blockers, so the bottom of the funnel stays trustworthy even when
            # the top is undercounted.
            analytics.record('checkout_created', visitor=order.get('visitor_id', ''),
                             source=order.get('visitor_source', 'direct'),
                             order_id=order_id, value=order['total'],
                             device=analytics.device_class(self.headers.get('User-Agent', '')))
            # Logged decoded: the wire format is unreadable, and when an invoice
            # comes back wrong this line is the only record of what we sent.
            print(f'  [Payment] Invoice items (u71/json_purchase_data): '
                  f'{urllib.parse.unquote(purchase_data) if purchase_data else "(none)"}')

            # `total` is server-authoritative (items + delivery fee, recomputed
            # above). The browser needs it back so its Purchase event reports
            # the amount actually charged — the cart alone has no delivery fee.
            self._json(200, {'ok': True,
                             'iframe_action': TRANZILA_IFRAME_BASE,
                             'iframe_fields': iframe_fields,
                             'iframe_url':    iframe_url,   # fallback, see above
                             'order_id': order_id, 'total': order['total']})
        except Exception as e:
            print(f'  [Payment/init] Error: {e}')
            self._json(500, {'ok': False, 'error': str(e)})

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', len(body))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print(f'  {self.address_string()} — {args[0]} {args[1]}')


if __name__ == '__main__':
    os.chdir(BASE_DIR)
    httpd = HTTPServer(('', PORT), Handler)

    sheets_ready = bool(SHEET_ID and os.path.exists(CREDENTIALS_FILE))
    store = load_store()
    analytics.init(STORE_DIR)
    # Gives meta_capi a local record of every CAPI send without it having to
    # know the analytics database exists.
    meta_capi.set_ledger(analytics.log_meta_event)
    # Loud, because a production container without STEELO_DATA_DIR pointed at a
    # mounted volume silently loses every discount and coupon on the next deploy.
    persistent = STORE_DIR != BASE_DIR
    print(f'\n  Steelo store  →  http://localhost:{PORT}')
    print(f'  Admin panel   →  http://localhost:{PORT}/admin.html')
    print(f'  Data store    →  {STORE_PATH} '
          f'{"✓ persistent" if persistent else "⚠ NOT persistent — set STEELO_DATA_DIR to a mounted volume"}')
    print(f'                   {len(store["overrides"])} product overrides · '
          f'{len(store["coupons"])} coupons · {len(store["redemptions"])} redemptions')
    print(f'  Analytics     →  {"✓ ready" if analytics.ready() else "⚠ disabled (could not open the database)"}')
    print(f'  Google Sheets →  {"✓ configured" if sheets_ready else "⚠ not configured (add SHEET_ID + credentials.json)"}')
    print(f'  Tranzila      →  {"✓ password set" if TRANZILA_PASSWORD else "⚠ TRANZILA_PASSWORD not set"}')
    print()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\n  Server stopped.')
