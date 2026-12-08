import os, re, json, hmac, secrets, sqlite3, hashlib, threading, mimetypes, subprocess, sys, time
try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None
    if os.getenv("DATABASE_URL"):
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "psycopg[binary]>=3.2,<4"])
        import psycopg
        from psycopg.rows import dict_row
import spectate
import chess_matches
from pathlib import Path
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs

BASE = Path(__file__).resolve().parent
DB = Path(os.getenv("DATABASE_PATH", str(BASE / "data.sqlite3")))
DB.parent.mkdir(parents=True, exist_ok=True)
LOCK = threading.RLock()
# The connected Minecraft client polls the withdrawal queue only while online.
BOT_POLL_STATE = {"last_seen": 0.0}
USE_POSTGRES = bool(os.getenv('DATABASE_URL'))
if USE_POSTGRES and psycopg is None:
    raise RuntimeError('PostgreSQL configured but psycopg is not installed')
MAX_BET = 3_000_000_000
# Exactly one authenticated admin account has delegated owner-level staff permissions.
# An ordinary player using this nickname does not gain privileged access.
DELEGATED_STAFF_USERNAME = "matysek67_admin"

def staff_owner_access(user):
    return bool(user and (
        user["role"] == "owner" or
        (user["role"] == "admin" and
         str(user["username"]).casefold() == DELEGATED_STAFF_USERNAME.casefold())
    ))


def now():
    return datetime.now(timezone.utc)

def pw_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 260000).hex()

class PGConnection:
    def __init__(self):
        self.conn = psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row, connect_timeout=12)
    def __enter__(self):
        self.conn.__enter__()
        return self
    def __exit__(self, *args):
        return self.conn.__exit__(*args)
    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s").replace(" COLLATE NOCASE", ""), params)

def db_open():
    if USE_POSTGRES:
        return PGConnection()
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    return db

def upgraded_invite(code):
    # A-J encode the first three digits without losing leading zeroes.
    return "".join("ABCDEFGHIJ"[int(digit)] for digit in code[:3]) + code[3:]


def issue_invite(db, owner_id):
    while True:
        code = (secrets.choice("KLMNPQRSTUVWXYZ")
                + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))
                + secrets.choice("23456789"))
        inserted = db.execute("""INSERT INTO invites(owner_id,code) VALUES (?,?)
                                 ON CONFLICT DO NOTHING""", (owner_id, code))
        if inserted.rowcount or db.execute("SELECT 1 FROM invites WHERE owner_id=?", (owner_id,)).fetchone():
            return


def setup_invites(db):
    db.execute("""CREATE TABLE IF NOT EXISTS invites (
        owner_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        code TEXT NOT NULL UNIQUE, used INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS invite_claims (
        player_id BIGINT PRIMARY KEY REFERENCES users(id),
        owner_id BIGINT NOT NULL UNIQUE REFERENCES users(id),
        CHECK (player_id <> owner_id))""")
    for invite in db.execute("SELECT code FROM invites WHERE substr(code,1,1) BETWEEN '0' AND '9'").fetchall():
        old = invite["code"]
        db.execute("UPDATE invites SET code=? WHERE code=?", (upgraded_invite(old), old))
    missing = db.execute("""SELECT id FROM users WHERE NOT EXISTS
                            (SELECT 1 FROM invites WHERE owner_id=users.id)""").fetchall()
    for user in missing:
        issue_invite(db, user["id"])


class InvalidInvite(ValueError):
    pass


def redeem_invite(db, player_id, raw_code):
    if not isinstance(raw_code, str) or not re.fullmatch(r"[A-Za-z0-9]{8}", raw_code.strip()):
        raise InvalidInvite("Enter an 8-character invite code.")
    code = raw_code.strip().upper()
    if code.isdigit():
        code = upgraded_invite(code)
    invite = db.execute("SELECT owner_id FROM invites WHERE code=?", (code,)).fetchone()
    if not invite:
        raise InvalidInvite("Invite code not found.")
    owner_id = invite["owner_id"]
    if owner_id == player_id:
        raise InvalidInvite("Enter a friend's code instead of your own.")
    claimed = db.execute("UPDATE invites SET used=1 WHERE code=? AND used=0", (code,))
    if not claimed.rowcount:
        raise InvalidInvite("This invite code has already been used.")
    claim = db.execute("""INSERT INTO invite_claims(player_id,owner_id) VALUES (?,?)
                          ON CONFLICT DO NOTHING""", (player_id, owner_id))
    if not claim.rowcount:
        raise InvalidInvite("You have already used a friend's code.")
    db.execute("UPDATE users SET balance=balance+500000 WHERE id=?", (owner_id,))


def seed_extra_admin(db):
    """Create the configured staff account once; never reset an existing password or balance."""
    name = os.getenv("EXTRA_ADMIN_USERNAME", "").strip()
    password = os.getenv("EXTRA_ADMIN_PASSWORD", "")
    if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", name) or len(password) < 8:
        return
    existing = db.execute("SELECT id,role FROM users WHERE lower(username)=lower(?)", (name,)).fetchone()
    if existing:
        return
    salt = secrets.token_hex(16)
    db.execute("INSERT INTO users(username,salt,pw,role,balance,approval) VALUES(?,?,?,'admin',0,'approved')",
               (name, salt, pw_hash(password, salt)))


def setup_postgres():
    with db_open() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS users (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            username TEXT NOT NULL, salt TEXT NOT NULL, pw TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'player', balance BIGINT NOT NULL DEFAULT 0,
            approval TEXT NOT NULL DEFAULT 'approved')""")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_username_lower_idx ON users (lower(username))")
        db.execute("CREATE TABLE IF NOT EXISTS admin_chat (id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id), message TEXT NOT NULL, created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        db.execute("""CREATE TABLE IF NOT EXISTS tickets (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id),
            kind TEXT NOT NULL, amount BIGINT NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
            response TEXT NOT NULL DEFAULT '', created TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            handled BIGINT DEFAULT 0)""")
        db.execute("""CREATE TABLE IF NOT EXISTS ticket_messages (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            ticket_id BIGINT NOT NULL REFERENCES tickets(id),
            sender_id BIGINT NOT NULL REFERENCES users(id),
            sender_kind TEXT NOT NULL, message TEXT NOT NULL,
            created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE INDEX IF NOT EXISTS ticket_messages_ticket_idx ON ticket_messages(ticket_id,id)")
        db.execute("""CREATE TABLE IF NOT EXISTS bot_console_logs (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            level TEXT NOT NULL DEFAULT 'info',
            line TEXT NOT NULL, created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id),
            expires TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS bot_payment_events (
            event_id TEXT PRIMARY KEY, player TEXT NOT NULL, amount BIGINT NOT NULL,
            raw_message TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'unverified',
            created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS bot_deposit_credits (
            event_id TEXT PRIMARY KEY REFERENCES bot_payment_events(event_id),
            ticket_id BIGINT NOT NULL UNIQUE REFERENCES tickets(id),
            user_id BIGINT NOT NULL REFERENCES users(id),
            amount BIGINT NOT NULL, created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS withdraw_reservations (
            ticket_id BIGINT PRIMARY KEY REFERENCES tickets(id),
            user_id BIGINT NOT NULL REFERENCES users(id),
            amount BIGINT NOT NULL CHECK (amount>0),
            status TEXT NOT NULL DEFAULT 'reserved',
            created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS withdraw_attempts (
            ticket_id BIGINT PRIMARY KEY REFERENCES tickets(id),
            token TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'claimed',
            evidence TEXT NOT NULL DEFAULT '', created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS suspended INTEGER NOT NULL DEFAULT 0")
        db.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login TEXT")
        db.execute("""CREATE TABLE IF NOT EXISTS staff_settings (
            setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL,
            changed_by BIGINT, changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS staff_audit (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            actor_id BIGINT NOT NULL REFERENCES users(id), target_id BIGINT,
            action TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}',
            created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS game_history (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id),
            game TEXT NOT NULL, stake BIGINT NOT NULL, payout BIGINT NOT NULL,
            net BIGINT NOT NULL, outcome TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '{}', created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE INDEX IF NOT EXISTS game_history_user_idx ON game_history(user_id,id DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS staff_audit_created_idx ON staff_audit(id DESC)")
        db.execute("""CREATE TABLE IF NOT EXISTS staff_notes (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id),
            actor_id BIGINT NOT NULL REFERENCES users(id),
            note TEXT NOT NULL, created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("UPDATE users SET approval='approved' WHERE approval IS NULL OR approval!='approved'")
        db.execute("CREATE TABLE IF NOT EXISTS mines_games (user_id BIGINT PRIMARY KEY REFERENCES users(id), bet BIGINT NOT NULL, mines INTEGER NOT NULL, bombs TEXT NOT NULL, revealed TEXT NOT NULL DEFAULT '[]', created TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        seed_owner(db)
        seed_extra_admin(db)
        setup_invites(db)
        chess_matches.setup(db, USE_POSTGRES)
        db.execute("DELETE FROM sessions WHERE expires<=?", (now().isoformat(),))

def seed_owner(db):
    owner = db.execute("SELECT id FROM users WHERE role='owner'").fetchone()
    name = os.getenv("OWNER_USERNAME", "").strip()
    password = os.getenv("OWNER_PASSWORD", "")
    if not owner and re.fullmatch(r"[A-Za-z0-9_]{3,16}", name) and len(password) >= 12:
        salt = secrets.token_hex(16)
        existing = db.execute("SELECT id FROM users WHERE lower(username)=lower(?)", (name,)).fetchone()
        if existing:
            db.execute("UPDATE users SET role='owner', salt=?, pw=?, approval='approved' WHERE id=?",
                       (salt, pw_hash(password, salt), existing["id"]))
        else:
            db.execute("INSERT INTO users(username,salt,pw,role,balance,approval) VALUES(?,?,?,'owner',0,'approved')",
                       (name, salt, pw_hash(password, salt)))

def setup():
    if USE_POSTGRES:
        return setup_postgres()
    with db_open() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE,
            salt TEXT NOT NULL, pw TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'player', balance INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
            kind TEXT NOT NULL, amount INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
            response TEXT NOT NULL DEFAULT '', created TEXT DEFAULT CURRENT_TIMESTAMP,
            handled INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS ticket_messages (
            id INTEGER PRIMARY KEY, ticket_id INTEGER NOT NULL REFERENCES tickets(id),
            sender_id INTEGER NOT NULL REFERENCES users(id),
            sender_kind TEXT NOT NULL, message TEXT NOT NULL,
            created TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS ticket_messages_ticket_idx ON ticket_messages(ticket_id,id);
        CREATE TABLE IF NOT EXISTS bot_console_logs (
            id INTEGER PRIMARY KEY, level TEXT NOT NULL DEFAULT 'info',
            line TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS admin_chat (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, message TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS bot_payment_events (
            event_id TEXT PRIMARY KEY, player TEXT NOT NULL, amount INTEGER NOT NULL,
            raw_message TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'unverified',
            created TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS bot_deposit_credits (
            event_id TEXT PRIMARY KEY, ticket_id INTEGER NOT NULL UNIQUE,
            user_id INTEGER NOT NULL, amount INTEGER NOT NULL,
            created TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS withdraw_attempts (
            ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id),
            token TEXT NOT NULL UNIQUE, status TEXT NOT NULL DEFAULT 'claimed',
            evidence TEXT NOT NULL DEFAULT '', created TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS withdraw_reservations (
            ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            amount INTEGER NOT NULL CHECK (amount>0),
            status TEXT NOT NULL DEFAULT 'reserved',
            created TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS staff_settings (
            setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL,
            changed_by INTEGER, changed_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS staff_audit (
            id INTEGER PRIMARY KEY, actor_id INTEGER NOT NULL, target_id INTEGER,
            action TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}',
            created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS game_history (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, game TEXT NOT NULL,
            stake INTEGER NOT NULL, payout INTEGER NOT NULL, net INTEGER NOT NULL,
            outcome TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}',
            created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE INDEX IF NOT EXISTS game_history_user_idx ON game_history(user_id,id DESC);
        CREATE INDEX IF NOT EXISTS staff_audit_created_idx ON staff_audit(id DESC);
        CREATE TABLE IF NOT EXISTS staff_notes (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, actor_id INTEGER NOT NULL,
            note TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP);
        """)
        db.execute("CREATE TABLE IF NOT EXISTS mines_games (user_id INTEGER PRIMARY KEY, bet INTEGER NOT NULL, mines INTEGER NOT NULL, bombs TEXT NOT NULL, revealed TEXT NOT NULL DEFAULT '[]', created TEXT DEFAULT CURRENT_TIMESTAMP)")
        cols = {r["name"] for r in db.execute("PRAGMA table_info(users)")}
        if "approval" not in cols:
            db.execute("ALTER TABLE users ADD COLUMN approval TEXT DEFAULT 'approved'")
        if "suspended" not in cols:
            db.execute("ALTER TABLE users ADD COLUMN suspended INTEGER NOT NULL DEFAULT 0")
        if "last_login" not in cols:
            db.execute("ALTER TABLE users ADD COLUMN last_login TEXT")
        db.execute("UPDATE users SET approval='approved' WHERE approval IS NULL OR approval!='approved'")
        owner = db.execute("SELECT id FROM users WHERE role='owner'").fetchone()
        name = os.getenv("OWNER_USERNAME", "").strip()
        password = os.getenv("OWNER_PASSWORD", "")
        if not owner and re.fullmatch(r"[A-Za-z0-9_]{3,16}", name) and len(password) >= 12:
            salt = secrets.token_hex(16)
            existing = db.execute("SELECT id FROM users WHERE username=? COLLATE NOCASE", (name,)).fetchone()
            if existing:
                db.execute("UPDATE users SET role='owner', salt=?, pw=?, approval='approved' WHERE id=?",
                           (salt, pw_hash(password, salt), existing["id"]))
            else:
                db.execute("INSERT INTO users(username,salt,pw,role,balance,approval) VALUES(?,?,?,'owner',0,'approved')",
                           (name, salt, pw_hash(password, salt)))
        seed_extra_admin(db)
        setup_invites(db)
        chess_matches.setup(db, USE_POSTGRES)
        db.execute("DELETE FROM sessions WHERE expires<=?", (now().isoformat(),))

def _deposit_time(value):
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace(" ", "T").replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def withdrawal_test_ticket():
    # Explicit operator opt-in for one small diagnostic transfer.
    value = os.getenv("AUTO_WITHDRAW_TEST_TICKET", "")
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,17}", value) else None


# Minecraft confirms /pay with the recipient and amount, without a ticket ID.
# Keep one send in flight and quarantine ambiguous payments with the same signature.
WITHDRAWAL_BLOCKED = """EXISTS (
    SELECT 1 FROM withdraw_attempts old JOIN tickets prior ON prior.id=old.ticket_id
    WHERE old.status='claimed' OR (old.status='needs_review'
        AND prior.amount=t.amount AND lower(prior.message)=lower(t.message))
)"""


def withdrawal_config():
    # Do not send any payment until an actual outgoing receipt format is verified.
    try:
        if os.getenv("AUTO_WITHDRAW_ENABLED") != "1":
            return None
        cutoff = _deposit_time(os.environ["AUTO_WITHDRAW_START_UTC"])
        pattern = re.compile(os.environ["AUTO_WITHDRAW_RECEIPT_REGEX"], re.I)
        if not {"player", "amount"} <= set(pattern.groupindex):
            return None
        cap = int(os.getenv("AUTO_WITHDRAW_MAX_AMOUNT", "1000"))
        daily = int(os.getenv("AUTO_WITHDRAW_DAILY_LIMIT", "5000"))
        if cap < 0 or daily < 0 or (cap and daily and daily < cap) or cutoff > now():
            return None
        return cutoff, pattern, cap, daily
    except (KeyError, ValueError, re.error):
        return None


MIN_DEPOSIT = 1_000_000
MAX_DEPOSIT = 3_000_000_000


def auto_credit_deposit(db, event_id, player, amount, raw_message, received_at=None):
    """Opt-in only. Requires independent validation of the payment source before enabling."""
    if os.getenv("AUTO_DEPOSIT_ENABLED") != "1" or not os.getenv("AUTO_DEPOSIT_START_UTC"):
        return "unverified"
    if USE_POSTGRES:
        db.execute("SELECT pg_advisory_xact_lock(2026112207)")
    try:
        cutoff = _deposit_time(os.environ["AUTO_DEPOSIT_START_UTC"])
    except ValueError:
        return "unverified"
    event = db.execute("SELECT created FROM bot_payment_events WHERE event_id=?", (event_id,)).fetchone()
    if not event or _deposit_time(event["created"]) < cutoff:
        return "unverified"
    receipt_time = _deposit_time(event["created"])
    if received_at is not None:
        try:
            if not isinstance(received_at, str) or len(received_at) > 40:
                return "needs_review"
            captured = _deposit_time(received_at)
            if captured < cutoff or abs((receipt_time - captured).total_seconds()) > 60:
                return "needs_review"
            receipt_time = min(receipt_time, captured)
        except (ValueError, TypeError, OverflowError):
            return "needs_review"
    if not MIN_DEPOSIT <= amount <= MAX_DEPOSIT:
        return "needs_review"
    receipt = re.fullmatch(r"(\.?[A-Za-z0-9_]{3,16}) paid you \$\s*([0-9,]+(?:\.[0-9]+)?)\s*([KMBT])?", raw_message, re.I)
    if not receipt or receipt.group(1).casefold() != player.casefold():
        return "needs_review"
    try:
        multiplier = {"": 1, "K": 10**3, "M": 10**6, "B": 10**9, "T": 10**12}[str(receipt.group(3) or "").upper()]
        parsed = Decimal(receipt.group(2).replace(",", "")) * multiplier
        if parsed != amount:
            return "needs_review"
    except (InvalidOperation, ValueError):
        return "needs_review"
    # Repeated payments of the same amount by the same player are legitimate.
    # Still allow only one credit per event ID and per deposit ticket.
    tickets = db.execute(
        "SELECT id,user_id,amount,message,created FROM tickets WHERE kind='deposit' AND status='open' AND amount=?",
        (amount,)).fetchall()
    matches = []
    for ticket in tickets:
        nick = re.search(r"\[MINECRAFT NICK\]\s+(\.?[A-Za-z0-9_]{3,16})(?![A-Za-z0-9_])",
                         ticket["message"])
        if (nick and nick.group(1).casefold() == player.casefold()
                and cutoff <= _deposit_time(ticket["created"]) <= receipt_time
                and (receipt_time - _deposit_time(ticket["created"])).total_seconds() <= 1800):
            matches.append(ticket)
    if len(matches) != 1:
        return "needs_review"
    ticket = matches[0]
    if db.execute("SELECT event_id FROM bot_deposit_credits WHERE event_id=? OR ticket_id=?",
                  (event_id, ticket["id"])).fetchone():
        return "needs_review"
    changed = db.execute(
        "UPDATE tickets SET status='approved',response=?,handled=0 WHERE id=? AND status='open'",
        ("Automatically credited from bot event " + event_id, ticket["id"]))
    if changed.rowcount != 1:
        return "needs_review"
    db.execute("INSERT INTO bot_deposit_credits(event_id,ticket_id,user_id,amount) VALUES(?,?,?,?)",
               (event_id, ticket["id"], ticket["user_id"], amount))
    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amount, ticket["user_id"]))
    db.execute("UPDATE bot_payment_events SET status='credited' WHERE event_id=?", (event_id,))
    return "credited"


def create_session(db, uid):
    token = secrets.token_urlsafe(40)
    db.execute("INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)",
               (hashlib.sha256(token.encode()).hexdigest(), uid,
                (now() + timedelta(days=365)).isoformat()))
    return token

BLACKJACK_HANDS = {}
def bj_card():
    return secrets.choice(["A","2","3","4","5","6","7","8","9","10","J","Q","K"])
def bj_score(cards):
    total=sum(11 if c=="A" else 10 if c in ("J","Q","K") else int(c) for c in cards)
    for c in cards:
        if c=="A" and total>21: total-=10
    return total

# Case Battle collectible drops are round scores only; they are not withdrawable items.
# The credit stake and 2x winner payout remain server-authoritative.
# Case Battle: a case has a fixed, server-validated price per spin.
# Loot is a virtual round score; final credit settlement is a 2x payout on a win.
CASE_BATTLE_ROUNDS = (1, 3, 5, 10)
CASE_BATTLE_CASES = {
    "dirt": {"name": "Dirt Pouch", "price": 10_000, "accent": "#a8895d", "preview": "dirt",
             "items": [("Dirt", "dirt"), ("Bread", "bread"), ("Iron Ingot", "iron_ingot"),
                       ("Golden Apple", "golden_apple"), ("Diamond", "diamond")]},
    "clover": {"name": "Lucky Clover", "price": 15_000, "accent": "#81c792", "preview": "emerald",
               "items": [("Wheat", "wheat"), ("Slimeball", "slime_ball"), ("Emerald", "emerald"),
                         ("Enchanted Book", "enchanted_book"), ("Totem", "totem_of_undying")]},
    "wooden": {"name": "Wooden Crate", "price": 25_000, "accent": "#d8b17f", "preview": "oak_log",
               "items": [("Wooden Sword", "wooden_sword"), ("Leather", "leather"), ("Iron Pickaxe", "iron_pickaxe"),
                         ("Gold Ingot", "gold_ingot"), ("Diamond Pickaxe", "diamond_pickaxe")]},
    "cobble": {"name": "Cobble Chest", "price": 50_000, "accent": "#c4c9cd", "preview": "cobblestone",
               "items": [("Flint", "flint"), ("Coal", "coal"), ("Iron Ingot", "iron_ingot"),
                         ("Diamond", "diamond"), ("Netherite Ingot", "netherite_ingot")]},
    "coin": {"name": "Coin Toss", "price": 100_000, "accent": "#ebcc63", "preview": "gold_ingot",
             "items": [("Gold Nugget", "gold_nugget"), ("Iron Ingot", "iron_ingot"), ("Gold Ingot", "gold_ingot"),
                       ("Golden Apple", "golden_apple"), ("Enchanted Golden Apple", "enchanted_golden_apple")]},
    "coal": {"name": "Coal Mine", "price": 250_000, "accent": "#8c99a4", "preview": "coal",
             "items": [("Coal", "coal"), ("Raw Iron", "raw_iron"), ("Gold Ingot", "gold_ingot"),
                       ("Diamond", "diamond"), ("Netherite Scrap", "netherite_scrap")]},
    "donut": {"name": "Donut Box", "price": 500_000, "accent": "#f6a5d6", "preview": "cake",
              "items": [("Cookie", "cookie"), ("Honey Bottle", "honey_bottle"), ("Cake", "cake"),
                        ("Golden Carrot", "golden_carrot"), ("Enchanted Golden Apple", "enchanted_golden_apple")]},
    "creeper": {"name": "Creeper Blast", "price": 10_000_000, "accent": "#67da87", "preview": "creeper_head",
                "items": [("Gunpowder", "gunpowder"), ("TNT", "tnt"), ("Ender Pearl", "ender_pearl"),
                          ("Diamond Sword", "diamond_sword"), ("Nether Star", "nether_star")]},
    "diamond": {"name": "Diamond Mine", "price": 250_000_000, "accent": "#86eaf6", "preview": "diamond",
                "items": [("Raw Iron", "raw_iron"), ("Lapis Lazuli", "lapis_lazuli"), ("Diamond", "diamond"),
                          ("Diamond Chestplate", "diamond_chestplate"), ("Netherite Ingot", "netherite_ingot")]},
    "emerald": {"name": "Emerald Village", "price": 2_500_000, "accent": "#71e7b0", "preview": "emerald",
                "items": [("Potato", "potato"), ("Wheat", "wheat"), ("Emerald", "emerald"),
                          ("Golden Carrot", "golden_carrot"), ("Totem", "totem_of_undying")]},
    "gold": {"name": "Gold Rush", "price": 1_000_000, "accent": "#ffce55", "preview": "gold_ingot",
             "items": [("Gold Nugget", "gold_nugget"), ("Copper Ingot", "copper_ingot"), ("Gold Ingot", "gold_ingot"),
                       ("Golden Carrot", "golden_carrot"), ("Golden Apple", "golden_apple")]},
    "nether": {"name": "Nether Fortress", "price": 50_000_000, "accent": "#e78068", "preview": "blaze_rod",
               "items": [("Nether Brick", "nether_brick"), ("Magma Cream", "magma_cream"), ("Blaze Rod", "blaze_rod"),
                         ("Ancient Debris", "ancient_debris"), ("Nether Star", "nether_star")]},
}
CASE_BATTLE_SCORE_FACTORS = (35, 75, 150, 300, 700)
CASE_BATTLE_RARITIES = ("common", "uncommon", "rare", "epic", "legendary")

def case_battle_pool(case_type, price=None):
    case = CASE_BATTLE_CASES[case_type]
    if price is None:
        price = case["price"]
    return [
        {"name": name, "texture": texture,
         "value": price * CASE_BATTLE_SCORE_FACTORS[i] // 100,
         "rarity": CASE_BATTLE_RARITIES[i]}
        for i, (name, texture) in enumerate(case["items"])
    ]

def case_battle_drops(case_type, rounds, player_wins, price=None):
    """Generate loot reveal scores consistent with the settled server outcome."""
    pool = case_battle_pool(case_type, price)
    for _ in range(60):
        drops = [{"player": secrets.choice(pool), "bot": secrets.choice(pool)}
                 for _ in range(rounds)]
        player_score = sum(drop["player"]["value"] for drop in drops)
        bot_score = sum(drop["bot"]["value"] for drop in drops)
        if player_score != bot_score:
            break
    if player_score == bot_score:
        drops = [{"player": pool[4], "bot": pool[0]} for _ in range(rounds)]
        player_score = sum(drop["player"]["value"] for drop in drops)
        bot_score = sum(drop["bot"]["value"] for drop in drops)
    if (player_score > bot_score) != player_wins:
        drops = [{"player": drop["bot"], "bot": drop["player"]} for drop in drops]
        player_score, bot_score = bot_score, player_score
    return drops, player_score, bot_score

# Staff settings use an allowlist; never write arbitrary keys supplied by the browser.
STAFF_SETTING_DEFAULTS = {"win_chance": "30", "games_paused": "0", "withdrawals_paused": "0"}

def staff_setting(db, key):
    row = db.execute("SELECT setting_value FROM staff_settings WHERE setting_key=?", (key,)).fetchone()
    return row["setting_value"] if row else STAFF_SETTING_DEFAULTS.get(key, "")

def staff_win_chance(db):
    try:
        return max(1, min(50, int(staff_setting(db, "win_chance"))))
    except (ValueError, TypeError):
        return 30

def case_price(db, case_id):
    default = CASE_BATTLE_CASES[case_id]["price"]
    row = db.execute("SELECT setting_value FROM staff_settings WHERE setting_key=?",
                     ("case_price_" + case_id,)).fetchone()
    if not row:
        return default
    try:
        price = int(row["setting_value"])
        return price if 1 <= price <= MAX_BET else default
    except (ValueError, TypeError):
        return default

def staff_audit(db, actor_id, action, target_id=None, details=None):
    db.execute("INSERT INTO staff_audit(actor_id,target_id,action,details) VALUES(?,?,?,?)",
               (actor_id, target_id, action, json.dumps(details or {}, ensure_ascii=False)[:1800]))

def log_game(db, user_id, game, stake, payout, outcome, details=None):
    db.execute("""INSERT INTO game_history(user_id,game,stake,payout,net,outcome,details)
                  VALUES(?,?,?,?,?,?,?)""",
               (user_id, game, stake, payout, payout-stake, outcome,
                json.dumps(details or {}, ensure_ascii=False)[:1800]))

# Mines uses actual 5x5 probability rather than a flat 30% coin-toss win rate.
MINES_TILES = 25
MINES_MAX_COUNT = 20  # Prevent one-click auto-wins.
MINES_MAX_PAYOUT = 1_000_000_000_000

def mines_multiplier_bps(mine_count, opened):
    """Payout in basis points: 1 mine 0.30x/+0.05x, 3 0.50x/+0.10x, 5 0.70x/+0.15x."""
    if not 1 <= mine_count <= 24 or not 1 <= opened <= MINES_TILES - mine_count:
        return 0
    # Interpolate between the advertised presets for all other mine counts.
    first_bps = 2000 + 1000 * mine_count
    step_bps = 250 * (mine_count + 1)
    return first_bps + (opened - 1) * step_bps

def mines_payout(bet, mine_count, opened):
    multiplier_bps = mines_multiplier_bps(mine_count, opened)
    if not multiplier_bps:
        return 0
    # Integer math keeps payouts exact, even for billion-credit bets.
    return min(MINES_MAX_PAYOUT, bet * multiplier_bps // 10_000)

def mines_state(row):
    if not row:
        return {"active": False}
    revealed = json.loads(row["revealed"])
    payout = mines_payout(row["bet"], row["mines"], len(revealed))
    return {"active":True, "bet":row["bet"], "mines":row["mines"],
            "revealed":revealed, "opened":len(revealed), "payout":payout,
            "multiplier":round(payout/row["bet"],4) if revealed else 1.0,
            "first_pick_multiplier":round(mines_multiplier_bps(row["mines"],1)/10_000,4),
            "step_multiplier":round((row["mines"]+1)*250/10_000,4)}

def mines_log(db, user_id, bet, payout, outcome, mines, safe_picks):
    log_game(db,user_id,"mines",bet,payout,outcome,
             {"mines":mines, "safe_picks":safe_picks})

class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, payload, cookie=None):
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def fail(self, status, message):
        self.send_json(status, {"error": message})

    def payload(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 20000:
                return {}
            data = json.loads(self.rfile.read(length))
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    def token(self):
        try:
            cookies = SimpleCookie()
            cookies.load(self.headers.get("Cookie", ""))
            return cookies["session"].value if "session" in cookies else None
        except Exception:
            return None

    def me(self):
        token = self.token()
        if not token:
            return None
        with db_open() as db:
            row = db.execute("""
                SELECT u.id,u.username,u.role,u.balance,u.suspended FROM sessions s
                JOIN users u ON u.id=s.user_id
                WHERE s.token_hash=? AND s.expires>? AND u.suspended=0
            """, (hashlib.sha256(token.encode()).hexdigest(), now().isoformat())).fetchone()
        if not row:
            return None
        identity = dict(row)
        identity["can_manage_staff"] = staff_owner_access(identity)
        return identity

    def cookie(self, token):
        cookie = "session=" + token + "; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000"
        if os.getenv("RENDER") or os.getenv("COOKIE_SECURE") == "1":
            cookie += "; Secure"
        return cookie

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/bot/status":
            online = (time.monotonic() - BOT_POLL_STATE["last_seen"]) < 50
            status = {
                "online": bool(online),
                "withdraw_automatic": bool(withdrawal_config()),
                "deposit_automatic": os.getenv("AUTO_DEPOSIT_ENABLED") == "1"
            }
            user = self.me()
            if user and user["role"] in ("admin", "owner"):
                sample = BOT_POLL_STATE.get("balance")
                status["bot_balance"] = sample[1] if online and sample and time.monotonic()-sample[0] < 75 else None
            return self.send_json(200, status)
        if path == "/api/deposits/status":
            active = (os.getenv("AUTO_DEPOSIT_ENABLED") == "1"
                      and bool(os.getenv("AUTO_DEPOSIT_START_UTC")))
            if active:
                try:
                    active = _deposit_time(os.environ["AUTO_DEPOSIT_START_UTC"]) <= now()
                except ValueError:
                    active = False
            return self.send_json(200, {
                "auto_deposit_enabled": bool(active),
                "min_automatic_amount": MIN_DEPOSIT,
                "max_automatic_amount": MAX_DEPOSIT,
                "max_automatic_amount_per_user_24h": None,
                "payment_deadline_minutes": 30,
                "note": "Only fresh unambiguous bot-reported payments are eligible. Minecraft bot must be online; unmatched payments require review.",
            })
        if path == "/api/bot/withdrawals/pending":
            expected = os.getenv("BOT_API_KEY", "")
            provided = self.headers.get("X-Bot-Api-Key", "")
            if not expected or not hmac.compare_digest(provided, expected):
                return self.fail(401, "Unauthorized")
            BOT_POLL_STATE["last_seen"] = time.monotonic()
            with db_open() as db:
                if staff_setting(db, "withdrawals_paused") == "1":
                    return self.send_json(200, {"withdrawals": [], "mode": "owner_paused",
                                                "auto_payout_enabled": False})
                rows = db.execute(
                    """SELECT t.id,t.amount,t.message,r.status FROM withdraw_reservations r
                       JOIN tickets t ON t.id=r.ticket_id
                       WHERE r.status='reserved' AND t.status='open'
                       AND NOT EXISTS (SELECT 1 FROM withdraw_attempts a WHERE a.ticket_id=t.id)
                       AND NOT """ + WITHDRAWAL_BLOCKED + " ORDER BY t.id LIMIT 50").fetchall()
            items = []
            for row in rows:
                nick = re.fullmatch(r"\[MINECRAFT NICK\] (\.?[A-Za-z0-9_]{3,16})", row["message"])
                if nick:
                    items.append({"ticket_id": row["id"], "amount": row["amount"],
                                  "player": nick.group(1), "status": row["status"]})
            test_ticket = withdrawal_test_ticket()
            if test_ticket:
                items = [item for item in items if item["ticket_id"] == test_ticket and 1 <= item["amount"] <= 100]
                return self.send_json(200, {"withdrawals": items, "mode": "diagnostic_one_shot",
                                            "auto_payout_enabled": True})
            return self.send_json(200, {"withdrawals": items, "mode": "automatic" if withdrawal_config() else "preview_only",
                                        "auto_payout_enabled": bool(withdrawal_config())})
        if path == "/api/bot/health":
            expected = os.getenv("BOT_API_KEY", "")
            provided = self.headers.get("X-Bot-Api-Key", "")
            if not expected or not hmac.compare_digest(provided, expected):
                return self.fail(401, "Unauthorized")
            return self.send_json(200, {"ok": True, "service": "donut-royale-bot"})
        if path == "/":
            path = "/index.html"
        if path in ("/jingle-bells.mp3", "/google4ee39d7ceeb4c5a3.html", "/robots.txt", "/sitemap.xml", "/arcade-plus.js", "/chess-3d.js", "/arcade-plus.css", "/chess-rules.js", "/chess-worker.js", "/index.html", "/favicon.svg", "/game-thumbnails.webp", "/coinflip-thumbnail-hd.webp", "/coinflip-thumbnail-mobile.webp", "/lucky-dice-thumbnail-hd.webp", "/lucky-dice-thumbnail-mobile.webp", "/coin-heads.png", "/coin-tails.png", "/style.css", "/app.js", "/coin-sonic-hd.svg", "/coin-tails-hd.svg", "/bot-client-v3.js"):
            file = BASE / path.lstrip("/")
            if not file.is_file():
                return self.fail(404, "File not found")
            data = file.read_bytes()
            kind = mimetypes.guess_type(str(file))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", kind + ("; charset=utf-8" if kind.startswith("text/") else ""))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store" if path == "/index.html" else "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/chess/status":
            return self.send_json(200, {"ready":chess_matches.engine_ready.is_set()})
        if path == "/api/me":
            user = self.me()
            if user:
                with db_open() as db:
                    user["invite_claimed"] = bool(db.execute("SELECT 1 FROM invite_claims WHERE player_id=?", (user["id"],)).fetchone())
                    invite = db.execute("SELECT code,used FROM invites WHERE owner_id=?", (user["id"],)).fetchone()
                if invite:
                    user.update(invite_code=None if invite["used"] else invite["code"], invite_used=bool(invite["used"]))
            return self.send_json(200, {"user": user})
        if path == "/api/casebattle/catalog":
            with db_open() as db:
                catalog = [
                    {"id": case_id, "name": case["name"], "price": case_price(db, case_id),
                     "accent": case["accent"], "preview": case["preview"],
                     "pool": case_battle_pool(case_id, case_price(db, case_id))}
                    for case_id, case in CASE_BATTLE_CASES.items()
                ]
                chance = staff_win_chance(db)
            catalog.sort(key=lambda c: c["price"])
            return self.send_json(200, {
                "cases": catalog, "rounds": list(CASE_BATTLE_ROUNDS), "max_bet": MAX_BET,
                "payout_multiplier": 2, "win_chance_percent": chance
            })
        if path == "/api/rules":
            with db_open() as db:
                chance = staff_win_chance(db)
                games_paused = staff_setting(db, "games_paused") == "1"
                withdrawals_paused = staff_setting(db, "withdrawals_paused") == "1"
            return self.send_json(200, {"max_bet": MAX_BET, "win_chance_percent": chance,
                                        "loss_chance_percent": 100-chance, "payout_multiplier": 2,
                                        "games_paused": games_paused, "withdrawals_paused": withdrawals_paused,
                                        "all_in_always_loses": True})
        user = self.me()
        if not user:
            return self.fail(401, "Please log in")
        if path == "/api/chess/state":
            with db_open() as db:
                result = chess_matches.state(db, user["id"])
            return self.send_json(200, result)
        if path.startswith("/api/spectate/"):
            game = path.rsplit("/", 1)[-1]
            if game == "chess":
                with db_open() as db:
                    tables = chess_matches.spectator_tables(db)
                return self.send_json(200, {"tables": tables})
            if game not in spectate.GAMES:
                return self.fail(404, "Unknown table")
            return self.send_json(200, {"tables": spectate.tables(game)})
        if path == "/api/mines/state":
            with db_open() as db:
                current = db.execute("SELECT bet,mines,revealed FROM mines_games WHERE user_id=?",
                                     (user["id"],)).fetchone()
            return self.send_json(200, {"round":mines_state(current),
                                        "max_bet":MAX_BET,
                                        "max_payout":MINES_MAX_PAYOUT,
                                        "payout_formula":"risk_scaled",
                                        "first_pick_bps_formula":"2000+1000*mines",
                                        "step_bps_formula":"250*(mines+1)"})
        if path == "/api/admin/bot-auto-deposit-preview":
            if user["role"] not in ("owner", "admin"):
                return self.fail(403, "Staff only")
            # Dry-run only. Never modify balances based on chat text or bot-generated IDs.
            with db_open() as db:
                events = [dict(r) for r in db.execute(
                    """SELECT event_id,player,amount,status,created FROM bot_payment_events
                       WHERE status='unverified' ORDER BY created DESC, event_id DESC
                       LIMIT 1000""").fetchall()]
                tickets = [dict(r) for r in db.execute(
                    """SELECT t.id,t.user_id,t.amount,t.message,t.created,u.username AS account_username
                       FROM tickets t JOIN users u ON u.id=t.user_id
                       WHERE t.kind='deposit' AND t.status='open'
                       ORDER BY t.id DESC LIMIT 1000""").fetchall()]
            pair_events = {}
            pair_tickets = {}
            for event in events:
                matches = []
                for ticket in tickets:
                    nick = re.search(r"\[MINECRAFT NICK\]\s+(\.?[A-Za-z0-9_]{3,16})(?![A-Za-z0-9_])",
                                     ticket["message"])
                    if (nick and nick.group(1).casefold() == event["player"].casefold()
                            and ticket["amount"] == event["amount"]):
                        matches.append(ticket)
                        pair_tickets.setdefault(ticket["id"], []).append(event["event_id"])
                pair_events[event["event_id"]] = matches
            results = []
            for event in events:
                matches = pair_events[event["event_id"]]
                if not matches:
                    decision = "no_open_ticket"
                elif len(matches) > 1:
                    decision = "ambiguous_tickets"
                elif len(pair_tickets[matches[0]["id"]]) > 1:
                    decision = "ambiguous_events"
                else:
                    decision = "candidate_needs_verification"
                results.append({
                    "event_id": event["event_id"], "player": event["player"],
                    "amount": event["amount"], "decision": decision,
                    "ticket_ids": [t["id"] for t in matches],
                })
            return self.send_json(200, {
                "mode": "dry_run", "auto_credit_enabled": False,
                "events": results,
                "warning": "System chat and UUIDs do not establish a unique authentic payment. "
                           "No balance changes or automatic approvals are made.",
            })
        if path == "/api/admin/bot-deposit-matches":
            if user["role"] not in ("owner", "admin"):
                return self.fail(403, "Staff only")
            with db_open() as db:
                events = db.execute("""SELECT event_id,player,amount,status,created FROM bot_payment_events
                                       WHERE status='unverified' ORDER BY created DESC, event_id DESC
                                       LIMIT 100""").fetchall()
                tickets = db.execute("""SELECT t.id,t.user_id,t.amount,t.message,u.username AS account_username
                                        FROM tickets t JOIN users u ON u.id=t.user_id
                                        WHERE t.kind='deposit' AND t.status='open'
                                        ORDER BY t.id DESC LIMIT 1000""").fetchall()
            candidates = []
            for event in events:
                event_data = dict(event)
                matches = []
                for ticket in tickets:
                    nick = re.search(r"\[MINECRAFT NICK\]\s+(\.?[A-Za-z0-9_]{3,16})(?![A-Za-z0-9_])", ticket["message"])
                    if (nick and nick.group(1).casefold() == event["player"].casefold()
                            and ticket["amount"] == event["amount"]):
                        matches.append({"ticket_id": ticket["id"], "user_id": ticket["user_id"],
                                        "account_username": ticket["account_username"]})
                event_data["matching_tickets"] = matches
                candidates.append(event_data)
            return self.send_json(200, {"candidates": candidates,
                                        "warning": "Nickname/amount matches are not proof of payment or ownership"})
        if path == "/api/admin/bot-payment-events":
            if user["role"] not in ("owner", "admin"):
                return self.fail(403, "Staff only")
            with db_open() as db:
                rows = db.execute("""SELECT event_id,player,amount,raw_message,status,created
                                     FROM bot_payment_events ORDER BY created DESC, event_id DESC LIMIT 100""").fetchall()
            return self.send_json(200, {"events": [dict(r) for r in rows]})
        if path == "/api/staff/overview":
            if user["role"] not in ("admin","owner"):
                return self.fail(403, "Staff only")
            with db_open() as db:
                economy = db.execute("""SELECT COUNT(*) AS user_count,
                                               COALESCE(SUM(balance),0) AS credits,
                                               SUM(CASE WHEN role='admin' THEN 1 ELSE 0 END) AS admin_count,
                                               SUM(CASE WHEN suspended=1 THEN 1 ELSE 0 END) AS suspended_count
                                        FROM users""").fetchone()
                tickets = db.execute("""SELECT kind,COUNT(*) AS n,COALESCE(SUM(amount),0) AS amount
                                        FROM tickets WHERE status='open' GROUP BY kind""").fetchall()
                games = db.execute("""SELECT game,COUNT(*) AS plays,COALESCE(SUM(stake),0) AS staked,
                                             COALESCE(SUM(payout),0) AS paid,
                                             COALESCE(SUM(stake-payout),0) AS house_net
                                      FROM game_history GROUP BY game ORDER BY game""").fetchall()
                recent = db.execute("""SELECT h.id,h.game,h.stake,h.payout,h.net,h.outcome,h.created,u.username
                                       FROM game_history h JOIN users u ON u.id=h.user_id
                                       ORDER BY h.id DESC LIMIT 10""").fetchall()
                settings = {"win_chance": staff_win_chance(db),
                            "games_paused": staff_setting(db,"games_paused")=="1",
                            "withdrawals_paused": staff_setting(db,"withdrawals_paused")=="1",
                            "max_bet": MAX_BET}
            return self.send_json(200, {"economy":dict(economy),
                                        "tickets":[dict(x) for x in tickets],
                                        "games":[dict(x) for x in games],
                                        "recent":[dict(x) for x in recent],
                                        "settings":settings, "bot_online":time.monotonic()-BOT_POLL_STATE["last_seen"]<50,
                                        "history_note":"Game history records only rounds completed after this staff panel was installed."})
        if path == "/api/staff/players":
            if user["role"] not in ("admin","owner"):
                return self.fail(403, "Staff only")
            params=parse_qs(urlparse(self.path).query)
            query=(params.get("q",[""])[0] or "").strip()[:40]
            try:
                offset=max(0,min(10000,int(params.get("offset",["0"])[0])))
            except (TypeError,ValueError):
                offset=0
            with db_open() as db:
                rows=db.execute("""SELECT id,username,role,balance,suspended,last_login FROM users
                                   WHERE lower(username) LIKE lower(?)
                                   ORDER BY id DESC LIMIT 101 OFFSET ?""",
                                ("%"+query+"%",offset)).fetchall()
            return self.send_json(200, {"players":[dict(x) for x in rows[:100]],
                                        "has_more":len(rows)>100,"next_offset":offset+100,
                                        "query":query})
        if path == "/api/staff/game-history":
            if user["role"] not in ("admin","owner"):
                return self.fail(403, "Staff only")
            with db_open() as db:
                rows=db.execute("""SELECT g.id,u.username,g.game,g.stake,g.payout,g.net,
                                          g.outcome,g.details,g.created
                                   FROM game_history g JOIN users u ON u.id=g.user_id
                                   ORDER BY g.id DESC LIMIT 120""").fetchall()
            return self.send_json(200, {"history":[dict(x) for x in rows]})
        if path == "/api/staff/notes":
            if user["role"] not in ("admin","owner"):
                return self.fail(403, "Staff only")
            params=parse_qs(urlparse(self.path).query)
            raw=params.get("user_id",[""])[0]
            try:
                target=int(raw)
            except (ValueError,TypeError):
                return self.fail(400,"Player ID required")
            with db_open() as db:
                rows=db.execute("""SELECT n.id,n.note,n.created,u.username AS author
                                   FROM staff_notes n JOIN users u ON u.id=n.actor_id
                                   WHERE n.user_id=? ORDER BY n.id DESC LIMIT 30""",(target,)).fetchall()
            return self.send_json(200, {"notes":[dict(x) for x in rows]})
        if path == "/api/staff/audit":
            if not staff_owner_access(user):
                return self.fail(403, "Owner only")
            with db_open() as db:
                rows=db.execute("""SELECT a.id,a.action,a.target_id,a.details,a.created,
                                          u.username AS actor,t.username AS target
                                   FROM staff_audit a JOIN users u ON u.id=a.actor_id
                                   LEFT JOIN users t ON t.id=a.target_id
                                   ORDER BY a.id DESC LIMIT 130""").fetchall()
            return self.send_json(200, {"audit":[dict(x) for x in rows]})
        if path == "/api/staff/bot":
            if user["role"] not in ("admin","owner"):
                return self.fail(403, "Staff only")
            with db_open() as db:
                queue=db.execute("""SELECT COUNT(*) AS count,COALESCE(SUM(amount),0) AS amount
                                    FROM withdraw_reservations WHERE status='reserved'""").fetchone()
                events=db.execute("""SELECT status,COUNT(*) AS count
                                     FROM bot_payment_events GROUP BY status""").fetchall()
                paused=staff_setting(db,"withdrawals_paused")=="1"
            return self.send_json(200, {"online":time.monotonic()-BOT_POLL_STATE["last_seen"]<50,
                                        "withdrawals_paused":paused,
                                        "queue":dict(queue), "events":[dict(x) for x in events],
                                        "automatic_withdrawals_configured":bool(withdrawal_config())})
        if path == "/api/staff/console":
            if user["role"] not in ("admin", "owner"):
                return self.fail(403, "Staff only")
            with db_open() as db:
                rows = db.execute("""SELECT id,level,line,created FROM bot_console_logs
                                     ORDER BY id DESC LIMIT 160""").fetchall()
            return self.send_json(200, {"lines": [dict(x) for x in reversed(rows)],
                                        "read_only": True,
                                        "note": "Bot-forwarded output only; remote shell commands are disabled."})
        if path == "/api/ticket/messages":
            raw = parse_qs(urlparse(self.path).query).get("id", [""])[0]
            try:
                ticket_id = int(raw)
                if ticket_id <= 0: raise ValueError()
            except (TypeError, ValueError):
                return self.fail(400, "Valid ticket ID required")
            with db_open() as db:
                ticket = db.execute("""SELECT id,user_id,kind,status,message,response FROM tickets
                                       WHERE id=?""", (ticket_id,)).fetchone()
                if not ticket or ticket["kind"] != "support":
                    return self.fail(404, "Support ticket not found")
                if user["role"] not in ("admin","owner") and ticket["user_id"] != user["id"]:
                    return self.fail(403, "This is not your ticket")
                rows = db.execute("""SELECT id,sender_kind,message,created FROM (
                    SELECT id,sender_kind,message,created FROM ticket_messages
                    WHERE ticket_id=? ORDER BY id DESC LIMIT 150
                ) history ORDER BY id""", (ticket_id,)).fetchall()
            # Never send staff user IDs, usernames, or owner status to a player.
            messages = [{"id":r["id"],"author":"Admin" if r["sender_kind"]=="staff" else "Player",
                         "message":r["message"],"created":str(r["created"])} for r in rows]
            return self.send_json(200, {"ticket":{"id":ticket["id"],"status":ticket["status"],
                                                  "message":ticket["message"],"response":ticket["response"]},
                                        "messages":messages})
        if path == "/api/wallet/history":
            # The cashier always shows only this logged-in player's own transfers,
            # including completed payouts (staff ticket queue lists open tickets only).
            with db_open() as db:
                rows = db.execute("""SELECT t.id,t.amount,t.status,t.created,t.message,
                                            r.status AS payout_status
                                     FROM tickets t LEFT JOIN withdraw_reservations r
                                         ON r.ticket_id=t.id
                                     WHERE t.user_id=? AND t.kind='withdraw'
                                     ORDER BY t.id DESC LIMIT 20""", (user["id"],)).fetchall()
            return self.send_json(200, {"withdrawals": [dict(row) for row in rows]})
        if path == "/api/tickets":
            with db_open() as db:
                if user["role"] in ("owner", "admin"):
                    rows = db.execute("""SELECT t.*,u.username FROM tickets t JOIN users u ON u.id=t.user_id
                                         WHERE t.status='open' ORDER BY t.id DESC""").fetchall()
                else:
                    rows = db.execute("""SELECT t.*,u.username FROM tickets t JOIN users u ON u.id=t.user_id
                                         WHERE t.user_id=? ORDER BY t.id DESC LIMIT 100""",
                                      (user["id"],)).fetchall()
            if user["role"] in ("owner","admin"):
                items = [dict(r) for r in rows]
            else:
                # In particular, never leak the staff handler's ID or role.
                fields = ("id","user_id","kind","amount","message","status","response","created")
                items = [{key:r[key] for key in fields} for r in rows]
            return self.send_json(200, {"tickets": items})
        if path == "/api/admin-chat":
            if user["role"] not in ("owner", "admin"):
                return self.fail(403, "Staff only")
            with db_open() as db:
                rows = db.execute("SELECT c.id,c.user_id,c.message,c.created,u.username FROM admin_chat c JOIN users u ON u.id=c.user_id ORDER BY c.id DESC LIMIT 100").fetchall()
            return self.send_json(200, {"messages": [dict(row) for row in reversed(rows)]})
        if path == "/api/users":
            if user["role"] not in ("owner", "admin"):
                return self.fail(403, "Not allowed")
            with db_open() as db:
                rows = db.execute("SELECT id,username,role,balance FROM users ORDER BY id DESC").fetchall()
            return self.send_json(200, {"users": [dict(r) for r in rows]})
        return self.fail(404, "Not found")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/bot/balance":
            expected = os.getenv("BOT_API_KEY", "")
            if not expected or not hmac.compare_digest(self.headers.get("X-Bot-Api-Key", ""), expected):
                return self.fail(401, "Unauthorized")
            amount = self.payload().get("amount")
            if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,24}(?:[.][0-9]{1,12})?", amount):
                return self.fail(400, "Invalid balance")
            BOT_POLL_STATE["balance"] = (time.monotonic(), amount)
            return self.send_json(200, {"ok": True})
        if path in ("/api/bot/withdrawals/claim", "/api/bot/withdrawals/result"):
            expected = os.getenv("BOT_API_KEY", "")
            provided = self.headers.get("X-Bot-Api-Key", "")
            if not expected or not hmac.compare_digest(provided, expected):
                return self.fail(401, "Unauthorized")
            data = self.payload()
            tid = data.get("ticket_id")
            if type(tid) is not int or tid <= 0:
                return self.fail(400, "Invalid ticket")
            with LOCK, db_open() as db:
                if USE_POSTGRES:
                    db.execute("SELECT pg_advisory_xact_lock(2026112207)")
                ticket = db.execute("""SELECT t.*,r.status AS reservation_status FROM tickets t
                    JOIN withdraw_reservations r ON r.ticket_id=t.id WHERE t.id=? AND t.kind='withdraw'""",
                    (tid,)).fetchone()
                if not ticket:
                    return self.fail(404, "No reserved withdrawal")
                attempt = db.execute("SELECT * FROM withdraw_attempts WHERE ticket_id=?", (tid,)).fetchone()
                if path.endswith("/claim"):
                    if staff_setting(db,"withdrawals_paused")=="1":
                        return self.fail(409, "Owner has paused automatic payouts")
                    test_ticket = withdrawal_test_ticket()
                    config = withdrawal_config()
                    if attempt or ticket["status"] != "open" or ticket["reservation_status"] != "reserved":
                        return self.fail(409, "Withdrawal unavailable or already attempted")
                    if test_ticket:
                        if tid != test_ticket or not 1 <= ticket["amount"] <= 100:
                            return self.fail(409, "Only the selected diagnostic payout is authorized")
                        cap = daily = 100
                    else:
                        if not config:
                            return self.fail(409, "Automatic withdrawals are disabled")
                        cutoff, _, cap, daily = config
                        if (_deposit_time(ticket["created"]) < cutoff or ticket["amount"] < 1
                                or (cap and ticket["amount"] > cap)
                                or ticket["amount"] > 9_007_199_254_740_991):
                            return self.fail(409, "Withdrawal outside automatic limits")
                    blocked = db.execute("SELECT t.id FROM tickets t WHERE t.id=? AND " + WITHDRAWAL_BLOCKED,
                                         (tid,)).fetchone()
                    if blocked:
                        return self.fail(409, "A payout is in flight or a matching payment needs review")
                    recent = db.execute("""SELECT r.amount,a.created FROM withdraw_attempts a
                        JOIN withdraw_reservations r ON r.ticket_id=a.ticket_id""").fetchall()
                    if daily and ticket["amount"] + sum(r["amount"] for r in recent
                        if 0 <= (now()-_deposit_time(r["created"])).total_seconds() < 86400) > daily:
                        return self.fail(409, "Daily automatic payout limit reached")
                    nick = re.fullmatch(r"\[MINECRAFT NICK\] (\.?[A-Za-z0-9_]{3,16})", ticket["message"])
                    if not nick:
                        return self.fail(400, "Invalid Minecraft nickname")
                    token = secrets.token_hex(32)
                    db.execute("INSERT INTO withdraw_attempts(ticket_id,token) VALUES(?,?)", (tid,token))
                    db.execute("UPDATE tickets SET response=? WHERE id=?",
                               ("Bot payout attempt claimed; do not send manually until reconciled.",tid))
                    # Persist the claim before authorizing an external send.
                    (db.conn if USE_POSTGRES else db).commit()
                    return self.send_json(200, {"ticket_id":tid,"attempt_token":token,
                                                "player":nick.group(1),"amount":ticket["amount"]})
                token = data.get("attempt_token")
                evidence = data.get("evidence", [])
                if not attempt or not isinstance(token,str) or not hmac.compare_digest(token,attempt["token"]):
                    return self.fail(409, "Invalid payout attempt")
                if attempt["status"] != "claimed":
                    return self.send_json(200, {"status":attempt["status"]})
                if not isinstance(evidence,list) or len(evidence)>30 or any(not isinstance(line,str) or len(line)>500 for line in evidence):
                    return self.fail(400, "Invalid evidence")
                config = withdrawal_config()
                nick = re.fullmatch(r"\[MINECRAFT NICK\] (\.?[A-Za-z0-9_]{3,16})",ticket["message"])
                verified = False
                proof = ""
                if not withdrawal_test_ticket() and config and nick and data.get("source") == "system":
                    for line in evidence:
                        match = config[1].fullmatch(line)
                        if match and match.group("player").casefold() == nick.group(1).casefold():
                            try:
                                suffix = (match.groupdict().get("suffix") or "").upper()
                                verified = Decimal(match.group("amount").replace(",","")) * {
                                    "":1,"K":1000,"M":1000000,"B":1000000000,"T":1000000000000
                                }[suffix] == ticket["amount"]
                            except (InvalidOperation, ValueError, KeyError):
                                pass
                            if verified:
                                proof = line
                                break
                if verified and ticket["status"] == "open" and ticket["reservation_status"] == "reserved":
                    db.execute("UPDATE withdraw_reservations SET status='paid' WHERE ticket_id=?", (tid,))
                    db.execute("UPDATE tickets SET status='approved',response=?,handled=0 WHERE id=?",
                               ("Bot payout confirmed. "+proof,tid))
                    status = "paid"
                else:
                    status = "needs_review"
                    db.execute("UPDATE tickets SET response=? WHERE id=?",
                               ("Payout outcome unclear. Do not retry or refund until game transfer is checked.",tid))
                db.execute("UPDATE withdraw_attempts SET status=?,evidence=? WHERE ticket_id=?",
                           (status,proof or "\n".join(evidence)[:1000],tid))
            return self.send_json(200, {"status":status})
        if path == "/api/bot/console":
            expected = os.getenv("BOT_API_KEY", "")
            provided = self.headers.get("X-Bot-Api-Key", "")
            if not expected or not hmac.compare_digest(provided, expected):
                return self.fail(401, "Unauthorized")
            data = self.payload()
            lines = data.get("lines")
            if not isinstance(lines,list) or not 1 <= len(lines) <= 20:
                return self.fail(400, "Send 1-20 log entries")
            clean = []
            secret = re.compile(r"(?i)(bot[_ -]?api[_ -]?key|attempt[_ -]?token|authorization|bearer\s+|password|secret|session=|cookie:|\.env|token\s*[:=])")
            for entry in lines:
                if not isinstance(entry,dict):
                    return self.fail(400, "Invalid log entry")
                line,level=entry.get("text"),entry.get("level","info")
                if not isinstance(line,str) or not 1 <= len(line) <= 500 or level not in ("info","warn","error"):
                    return self.fail(400, "Invalid log entry")
                if secret.search(line):
                    continue
                line = re.sub(r"[\x00-\x1f\x7f]", " ", line).strip()
                if line:
                    clean.append((level,line))
            with LOCK, db_open() as db:
                for level,line in clean:
                    db.execute("INSERT INTO bot_console_logs(level,line) VALUES(?,?)",(level,line))
                if clean:
                    db.execute("""DELETE FROM bot_console_logs WHERE id NOT IN
                                  (SELECT id FROM bot_console_logs ORDER BY id DESC LIMIT 500)""")
            return self.send_json(200, {"ok":True,"stored":len(clean)})
        if path == "/api/bot/payment-event":
            expected = os.getenv("BOT_API_KEY", "")
            provided = self.headers.get("X-Bot-Api-Key", "")
            if not expected or not hmac.compare_digest(provided, expected):
                return self.fail(401, "Unauthorized")
            data = self.payload()
            event_id = data.get("event_id")
            player = data.get("player")
            amount = data.get("amount")
            raw_message = data.get("raw_message")
            if (not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", event_id)
                    or not isinstance(player, str) or not re.fullmatch(r"\.?[A-Za-z0-9_]{3,16}", player)
                    or type(amount) is not int or not 1 <= amount <= 1_000_000_000_000
                    or not isinstance(raw_message, str) or not 1 <= len(raw_message) <= 500):
                return self.fail(400, "Invalid payment event")
            with LOCK, db_open() as db:
                existing = db.execute("SELECT player,amount,raw_message,status FROM bot_payment_events WHERE event_id=?", (event_id,)).fetchone()
                if existing:
                    if (existing["player"], existing["amount"], existing["raw_message"]) != (player, amount, raw_message):
                        return self.fail(409, "Event ID already used for different data")
                    return self.send_json(200, {"ok": True, "duplicate": True, "status": existing["status"]})
                db.execute("INSERT INTO bot_payment_events(event_id,player,amount,raw_message) VALUES(?,?,?,?)",
                           (event_id, player, amount, raw_message))
                status = auto_credit_deposit(db, event_id, player, amount, raw_message, data.get("received_at"))
                if status == "needs_review":
                    db.execute("UPDATE bot_payment_events SET status='needs_review' WHERE event_id=?", (event_id,))
            return self.send_json(201, {"ok": True, "duplicate": False, "status": status})
        data = self.payload()
        if path == "/api/register":
            username = str(data.get("username", "")).strip()
            password = str(data.get("password", ""))
            if not re.fullmatch(r"\.?[A-Za-z0-9_]{3,16}", username):
                return self.fail(400, "Username must contain 3-16 letters, numbers or underscores, optionally starting with a dot for Bedrock")
            if not 8 <= len(password) <= 128:
                return self.fail(400, "Password must contain 8-128 characters")
            code = data.get("invite_code", "")
            salt = secrets.token_hex(16)
            password_hash = pw_hash(password, salt)
            try:
                with LOCK, db_open() as db:
                    cursor = db.execute("""INSERT INTO users(username,salt,pw,role,balance,approval)
                        VALUES (?,?,?,'player',100000,'approved') ON CONFLICT DO NOTHING"""
                        + (" RETURNING id" if USE_POSTGRES else ""), (username, salt, password_hash))
                    if not cursor.rowcount:
                        return self.fail(409, "Username already exists")
                    user_id = cursor.fetchone()["id"] if USE_POSTGRES else cursor.lastrowid
                    if code != "":
                        redeem_invite(db, user_id, code)
                    issue_invite(db, user_id)
                    token = create_session(db, user_id)
            except InvalidInvite as err:
                return self.fail(400, str(err))
            return self.send_json(200, {"ok": True}, self.cookie(token))
        if path == "/api/login":
            username = str(data.get("username", "")).strip()
            password = str(data.get("password", ""))
            with LOCK, db_open() as db:
                row = db.execute("SELECT * FROM users WHERE lower(username)=lower(?)", (username,)).fetchone()
                if not row or not hmac.compare_digest(pw_hash(password, row["salt"]), row["pw"]):
                    return self.fail(401, "Wrong username or password")
                if row["suspended"]:
                    return self.fail(403, "This account is suspended. Contact staff.")
                db.execute("UPDATE users SET last_login=? WHERE id=?", (now().isoformat(), row["id"]))
                token = create_session(db, row["id"])
            return self.send_json(200, {"ok": True}, self.cookie(token))
        if path == "/api/logout":
            token = self.token()
            if token:
                with LOCK, db_open() as db:
                    db.execute("DELETE FROM sessions WHERE token_hash=?",
                               (hashlib.sha256(token.encode()).hexdigest(),))
            return self.send_json(200, {"ok": True}, self.cookie("") + "; Max-Age=0")
        user = self.me()
        if not user:
            return self.fail(401, "Please log in")
        if path.startswith("/api/chess/"):
            return chess_matches.handle(self, path.rsplit("/", 1)[-1], user["id"], data, sys.modules[__name__])
        if path == "/api/invites/redeem":
            try:
                with LOCK, db_open() as db:
                    redeem_invite(db, user["id"], data.get("invite_code"))
            except InvalidInvite as err:
                return self.fail(400, str(err))
            return self.send_json(200, {"ok": True})
        if path in ("/api/mines/start", "/api/mines/pick", "/api/mines/cashout"):
            with LOCK, db_open() as db:
                if USE_POSTGRES:
                    db.execute("SELECT pg_advisory_xact_lock(?)", (20261122008 + int(user["id"]),))
                wallet = db.execute("SELECT balance FROM users WHERE id=?", (user["id"],)).fetchone()
                if not wallet:
                    return self.fail(404, "Player not found")
                current = db.execute("SELECT bet,mines,bombs,revealed FROM mines_games WHERE user_id=?",
                                     (user["id"],)).fetchone()
                if path == "/api/mines/start":
                    if staff_setting(db, "games_paused") == "1":
                        return self.fail(409, "Games are temporarily paused")
                    if current:
                        return self.fail(409, "Finish or cash out your current Mines round")
                    bet, count = data.get("amount"), data.get("mines")
                    if type(bet) is not int or not 1 <= bet <= MAX_BET:
                        return self.fail(400, "Bet must be from 1 to 3B credits")
                    if type(count) is not int or not 1 <= count <= MINES_MAX_COUNT:
                        return self.fail(400, "Choose 1 to 20 mines")
                    if bet > wallet["balance"]:
                        return self.fail(400, "Not enough credits")
                    db.execute("UPDATE users SET balance=balance-? WHERE id=?",(bet,user["id"]))
                    bombs = sorted(secrets.SystemRandom().sample(range(MINES_TILES),count))
                    db.execute("INSERT INTO mines_games(user_id,bet,mines,bombs,revealed) VALUES(?,?,?,?,?)",
                               (user["id"],bet,count,json.dumps(bombs),"[]"))
                    return self.send_json(200,{"status":"active",
                                               "round":mines_state({"bet":bet,"mines":count,"revealed":"[]"}),
                                               "balance":wallet["balance"]-bet})
                if not current:
                    return self.fail(409, "No active Mines round")
                bombs = json.loads(current["bombs"])
                revealed = json.loads(current["revealed"])
                bet, count = current["bet"], current["mines"]
                if path == "/api/mines/cashout":
                    if not revealed:
                        return self.fail(409, "Reveal a safe tile before cashing out")
                    payout = mines_payout(bet,count,len(revealed))
                    db.execute("DELETE FROM mines_games WHERE user_id=?", (user["id"],))
                    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (payout,user["id"]))
                    mines_log(db,user["id"],bet,payout,"win",count,len(revealed))
                    return self.send_json(200,{"status":"cashout","payout":payout,
                                               "profit":payout-bet,"balance":wallet["balance"]+payout,
                                               "bet":bet,"bombs":bombs,"revealed":revealed,
                                               "multiplier":round(payout/bet,4)})
                tile = data.get("tile")
                if type(tile) is not int or not 0 <= tile < MINES_TILES:
                    return self.fail(400, "Invalid Mines tile")
                if tile in revealed:
                    return self.fail(409, "Tile was already revealed")
                if tile in bombs:
                    db.execute("DELETE FROM mines_games WHERE user_id=?", (user["id"],))
                    mines_log(db,user["id"],bet,0,"lose",count,len(revealed))
                    return self.send_json(200,{"status":"lose","payout":0,"bet":bet,
                                               "balance":wallet["balance"],"bombs":bombs,
                                               "revealed":revealed,"exploded":tile})
                revealed.append(tile)
                if len(revealed) == MINES_TILES - count:
                    payout = mines_payout(bet,count,len(revealed))
                    db.execute("DELETE FROM mines_games WHERE user_id=?", (user["id"],))
                    db.execute("UPDATE users SET balance=balance+? WHERE id=?",(payout,user["id"]))
                    mines_log(db,user["id"],bet,payout,"win",count,len(revealed))
                    return self.send_json(200,{"status":"cashout","auto_win":True,
                                               "payout":payout,"profit":payout-bet,
                                               "balance":wallet["balance"]+payout,
                                               "bet":bet,"bombs":bombs,"revealed":revealed,
                                               "multiplier":round(payout/bet,4)})
                db.execute("UPDATE mines_games SET revealed=? WHERE user_id=?",
                           (json.dumps(revealed),user["id"]))
                return self.send_json(200,{"status":"active","round":mines_state({
                    "bet":bet,"mines":count,"revealed":json.dumps(revealed)}),
                    "balance":wallet["balance"]})
        if path in ("/api/staff/suspend","/api/staff/credit","/api/staff/note",
                    "/api/staff/setting","/api/staff/case-price"):
            if user["role"] not in ("admin","owner"):
                return self.fail(403, "Staff only")
            owner=staff_owner_access(user)
            if path in ("/api/staff/credit","/api/staff/setting","/api/staff/case-price") and not owner:
                return self.fail(403, "Owner only")
            with LOCK, db_open() as db:
                if path=="/api/staff/setting":
                    key=data.get("key")
                    value=data.get("value")
                    if key=="win_chance":
                        if type(value) is not int or not 1<=value<=50:
                            return self.fail(400, "Win chance must be between 1% and 50%")
                        value=str(value)
                    elif key in ("games_paused","withdrawals_paused"):
                        if type(value) is not bool:
                            return self.fail(400, "Expected true or false")
                        value="1" if value else "0"
                    else:
                        return self.fail(400, "Invalid setting")
                    before=staff_setting(db,key)
                    db.execute("""INSERT INTO staff_settings(setting_key,setting_value,changed_by)
                                  VALUES(?,?,?) ON CONFLICT(setting_key) DO UPDATE SET
                                  setting_value=excluded.setting_value,changed_by=excluded.changed_by,
                                  changed_at=CURRENT_TIMESTAMP""",(key,value,user["id"]))
                    staff_audit(db,user["id"],"setting."+key,None,{"before":before,"after":value})
                    return self.send_json(200, {"ok":True,"key":key,"value":value})
                if path=="/api/staff/case-price":
                    case_id=data.get("case")
                    price=data.get("price")
                    if not isinstance(case_id,str) or case_id not in CASE_BATTLE_CASES:
                        return self.fail(400,"Unknown case")
                    if type(price) is not int or not 1<=price<=MAX_BET:
                        return self.fail(400,"Case price must be 1 to 3B")
                    before=case_price(db,case_id)
                    db.execute("""INSERT INTO staff_settings(setting_key,setting_value,changed_by)
                                  VALUES(?,?,?) ON CONFLICT(setting_key) DO UPDATE SET
                                  setting_value=excluded.setting_value,changed_by=excluded.changed_by,
                                  changed_at=CURRENT_TIMESTAMP""",
                               ("case_price_"+case_id,str(price),user["id"]))
                    staff_audit(db,user["id"],"case.price",None,
                                {"case":case_id,"before":before,"after":price})
                    return self.send_json(200,{"ok":True,"case":case_id,"price":price})
                target_id=data.get("user_id")
                username=data.get("username")
                if type(target_id) is int and target_id>0:
                    target=db.execute("SELECT id,username,role,balance,suspended FROM users WHERE id=?",
                                      (target_id,)).fetchone()
                elif path=="/api/staff/credit" and isinstance(username,str) and re.fullmatch(r"\.?[A-Za-z0-9_]{3,16}",username.strip()):
                    target=db.execute("SELECT id,username,role,balance,suspended FROM users WHERE lower(username)=lower(?)",
                                      (username.strip(),)).fetchone()
                else:
                    return self.fail(400, "Enter a valid registered player nickname or account ID")
                if not target:
                    return self.fail(404,"Player not found. Check the registered nickname or ID.")
                target_id=target["id"]
                if path=="/api/staff/suspend":
                    suspended=data.get("suspended")
                    reason=data.get("reason")
                    if type(suspended) is not bool or not isinstance(reason,str) or not 5<=len(reason.strip())<=250:
                        return self.fail(400,"Choose status and give a reason (5-250 characters)")
                    if target["id"]==user["id"] or target["role"]=="owner" or (target["role"]=="admin" and not owner):
                        return self.fail(403,"Cannot suspend this staff account")
                    new_value=1 if suspended else 0
                    if target["suspended"]==new_value:
                        return self.send_json(200,{"ok":True,"unchanged":True})
                    db.execute("UPDATE users SET suspended=? WHERE id=?",(new_value,target_id))
                    if suspended:
                        db.execute("DELETE FROM sessions WHERE user_id=?",(target_id,))
                    staff_audit(db,user["id"],"account.suspend" if suspended else "account.unsuspend",
                                target_id,{"reason":reason.strip()})
                    return self.send_json(200,{"ok":True,"username":target["username"],
                                                "suspended":bool(new_value)})
                if path=="/api/staff/note":
                    note=data.get("note")
                    if not isinstance(note,str) or not 3<=len(note.strip())<=500:
                        return self.fail(400,"Note must have 3-500 characters")
                    if target["role"]=="owner" and not owner:
                        return self.fail(403,"Owner notes are restricted")
                    db.execute("INSERT INTO staff_notes(user_id,actor_id,note) VALUES(?,?,?)",
                               (target_id,user["id"],note.strip()))
                    staff_audit(db,user["id"],"account.note",target_id,{"note":note.strip()[:300]})
                    return self.send_json(200,{"ok":True})
                if path=="/api/staff/credit":
                    delta=data.get("delta")
                    reason=data.get("reason")
                    if type(delta) is not int or delta==0 or abs(delta)>1000000000:
                        return self.fail(400,"Adjust 1 to 1B credits per action")
                    if not isinstance(reason,str) or not 8<=len(reason.strip())<=250:
                        return self.fail(400,"Reason must have 8-250 characters")
                    # Real owner may adjust their own balance, with an audit trail.
                    # Delegated staff cannot credit themselves or the protected owner.
                    if target["role"]=="owner" and not (user["role"]=="owner" and target_id==user["id"]):
                        return self.fail(403,"Owner balance is protected")
                    if target_id==user["id"] and user["role"]!="owner":
                        return self.fail(403,"Staff cannot adjust their own credits")
                    updated_balance=target["balance"]+delta
                    if not 0<=updated_balance<=10000000000000:
                        return self.fail(400,"Balance cannot become negative or exceed 10T")
                    changed=db.execute("UPDATE users SET balance=balance+? WHERE id=?",
                                       (delta,target_id))
                    if changed.rowcount!=1:
                        return self.fail(409,"Player balance changed")
                    staff_audit(db,user["id"],"credits.adjust",target_id,
                                {"delta":delta,"before":target["balance"],"after":updated_balance,
                                 "reason":reason.strip()})
                    return self.send_json(200,{"ok":True,"username":target["username"],
                                                "balance":updated_balance})
        if path == "/api/ticket/message":
            ticket_id, message = data.get("id"), data.get("message")
            if type(ticket_id) is not int or ticket_id <= 0 or not isinstance(message,str) or not 1 <= len(message.strip()) <= 1000:
                return self.fail(400, "Ticket ID and a 1-1000 character message are required")
            with LOCK, db_open() as db:
                ticket = db.execute("SELECT id,user_id,kind,status FROM tickets WHERE id=?",(ticket_id,)).fetchone()
                if not ticket or ticket["kind"]!="support":
                    return self.fail(404, "Support ticket not found")
                if user["role"] not in ("admin","owner") and ticket["user_id"] != user["id"]:
                    return self.fail(403, "This is not your ticket")
                if ticket["status"]!="open":
                    return self.fail(409, "This ticket is closed")
                n = db.execute("SELECT COUNT(*) AS n FROM ticket_messages WHERE ticket_id=?",(ticket_id,)).fetchone()["n"]
                if n >= 250:
                    return self.fail(409, "This conversation is full. Create another ticket")
                sender = "staff" if user["role"] in ("owner","admin") else "player"
                db.execute("""INSERT INTO ticket_messages(ticket_id,sender_id,sender_kind,message)
                              VALUES(?,?,?,?)""",(ticket_id,user["id"],sender,message.strip()))
            return self.send_json(200, {"ok":True})
        if path == "/api/tickets":
            kind = data.get("kind")
            amount = data.get("amount", 0)
            message = str(data.get("message", "")).strip()
            if kind not in ("deposit", "withdraw", "support"):
                return self.fail(400, "Invalid ticket type")
            if type(amount) is not int or amount < 0 or amount > 1_000_000_000_000 or (kind != "support" and amount == 0) or len(message) > 1000:
                return self.fail(400, "Invalid ticket amount or message")
            if kind == "support" and (amount != 0 or len(message) < 10):
                return self.fail(400, "Describe your support issue in at least 10 characters")
            nick = None
            if kind == "withdraw":
                if amount < 1_000_000:
                    return self.fail(400, "Minimum withdrawal is 1,000,000 credits")
                if not re.fullmatch(r"\[MINECRAFT NICK\] \.?[A-Za-z0-9_]{3,16}", message):
                    return self.fail(400, "Invalid Minecraft nickname")
            if kind == "deposit":
                if not MIN_DEPOSIT <= amount <= MAX_DEPOSIT:
                    return self.fail(400, "Deposit amount must be between 1M and 3B credits.")
                # New deposit tickets must contain one canonical nickname and /pay request.
                marker = re.fullmatch(
                    r"\[PAYMENT COMMAND\] /pay \.LeXimJames7858 ([0-9]+)\. "
                    r"\[PLAYER MESSAGE\] \[MINECRAFT NICK\] (\.?[A-Za-z0-9_]{3,16})",
                    message)
                if not marker or int(marker.group(1)) != amount:
                    return self.fail(400, "Invalid deposit request. Use the website deposit form.")
                nick = marker.group(2).casefold()
            with LOCK, db_open() as db:
                if USE_POSTGRES:
                    db.execute("SELECT pg_advisory_xact_lock(2026112207)")
                if kind == "support":
                    count = db.execute("""SELECT COUNT(*) AS n FROM tickets
                                          WHERE kind='support' AND status='open' AND user_id=?""",
                                       (user["id"],)).fetchone()["n"]
                    if count >= 5:
                        return self.fail(409, "You already have five open support tickets")
                if kind == "withdraw":
                    changed = db.execute("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
                                         (amount, user["id"], amount))
                    if changed.rowcount != 1:
                        return self.fail(400, "Not enough balance for withdrawal")
                if kind == "deposit":
                    existing = db.execute(
                        "SELECT id,message FROM tickets WHERE kind='deposit' AND status='open' AND amount=?",
                        (amount,)).fetchall()
                    for prior in existing:
                        oldnick = re.search(r"\[MINECRAFT NICK\]\s+(\.?[A-Za-z0-9_]{3,16})(?![A-Za-z0-9_])", prior["message"])
                        if oldnick and oldnick.group(1).casefold() == nick:
                            return self.fail(409, "A deposit for this Minecraft nickname and amount is already pending.")
                cursor = db.execute("INSERT INTO tickets(user_id,kind,amount,message) VALUES(?,?,?,?)"
                                    + (" RETURNING id" if USE_POSTGRES else ""),
                                    (user["id"], kind, amount, message))
                ticket_id = cursor.fetchone()["id"] if USE_POSTGRES else cursor.lastrowid
                if kind == "withdraw":
                    db.execute("INSERT INTO withdraw_reservations(ticket_id,user_id,amount) VALUES(?,?,?)",
                               (ticket_id, user["id"], amount))
                    db.execute("UPDATE tickets SET response=? WHERE id=?",
                               ("Credits reserved. Pending manual DonutSMP payout verification.", ticket_id))
            return self.send_json(200, {"ok": True, "ticket_id": ticket_id,
                                        "reserved": kind == "withdraw"})
        if path == "/api/ticket/review":
            if user["role"] not in ("owner", "admin"):
                return self.fail(403, "Not allowed")
            tid, status = data.get("id"), data.get("status")
            response = str(data.get("response", ""))[:1000]
            verified_amount = data.get("verified_amount")
            if type(tid) is not int or status not in ("approved", "rejected", "closed"):
                return self.fail(400, "Invalid review")
            with LOCK, db_open() as db:
                if USE_POSTGRES:
                    db.execute("SELECT pg_advisory_xact_lock(2026112207)")
                ticket = db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
                if not ticket or ticket["status"] != "open":
                    return self.fail(409, "Ticket already handled")
                # Financial approvals, refunds and manual payout confirmation are owner-only.
                if ticket["kind"] != "support" and not staff_owner_access(user):
                    return self.fail(403, "Only owner can review financial tickets")
                if ticket["kind"] == "withdraw":
                    attempt = db.execute("SELECT status,created FROM withdraw_attempts WHERE ticket_id=?", (tid,)).fetchone()
                    if attempt and attempt["status"] in ("claimed","needs_review"):
                        if (now()-_deposit_time(attempt["created"])).total_seconds() < 120:
                            return self.fail(409, "Bot payout attempt is still in progress")
                        if data.get("payout_reconciled") is not True:
                            return self.fail(409, "Independently reconcile the previous bot payout before handling this ticket")
                if status == "approved":
                    if ticket["kind"] == "deposit":
                        if type(verified_amount) is not int or not 0 <= verified_amount <= ticket["amount"]:
                            return self.fail(400, "Enter the verified deposit amount (0 to requested amount)")
                        db.execute("UPDATE users SET balance=balance+? WHERE id=?",
                                   (verified_amount, ticket["user_id"]))
                        response = ("Verified deposit credited: " + str(verified_amount) + ". " + response)[:1000]
                    elif ticket["kind"] == "withdraw":
                        if data.get("payout_confirmed") is not True:
                            return self.fail(400, "Confirm the actual DonutSMP payout before approving")
                        reservation = db.execute("SELECT * FROM withdraw_reservations WHERE ticket_id=?",
                                                 (tid,)).fetchone()
                        if reservation:
                            changed = db.execute("UPDATE withdraw_reservations SET status='paid' WHERE ticket_id=? AND status='reserved'",
                                                 (tid,))
                            if changed.rowcount != 1:
                                return self.fail(409, "Withdrawal already settled")
                        else:
                            # Legacy tickets did not reserve any balance.
                            changed = db.execute("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
                                                 (ticket["amount"], ticket["user_id"], ticket["amount"]))
                            if changed.rowcount != 1:
                                return self.fail(409, "Player does not have enough balance")
                        response = ("Manual DonutSMP payout confirmed. " + response)[:1000]
                    else:
                        return self.fail(400, "Close support tickets instead")
                if ticket["kind"] == "withdraw" and status in ("rejected", "closed"):
                    reservation = db.execute("SELECT * FROM withdraw_reservations WHERE ticket_id=?",
                                             (tid,)).fetchone()
                    if reservation:
                        changed = db.execute("UPDATE withdraw_reservations SET status='refunded' WHERE ticket_id=? AND status='reserved'",
                                             (tid,))
                        if changed.rowcount != 1:
                            return self.fail(409, "Withdrawal already settled")
                        db.execute("UPDATE users SET balance=balance+? WHERE id=?",
                                   (reservation["amount"], reservation["user_id"]))
                        response = ("Reserved credits refunded. " + response)[:1000]
                if ticket["kind"] == "withdraw" and attempt and attempt["status"] in ("claimed","needs_review"):
                    db.execute("UPDATE withdraw_attempts SET status='reconciled' WHERE ticket_id=?", (tid,))
                db.execute("UPDATE tickets SET status=?,response=?,handled=? WHERE id=?",
                           (status, response, user["id"], tid))
                staff_audit(db,user["id"],"ticket.review",ticket["user_id"],
                            {"ticket_id":tid,"kind":ticket["kind"],"status":status,
                             "verified_amount":verified_amount if ticket["kind"]=="deposit" else None,
                             "payout_confirmed":data.get("payout_confirmed") is True,
                             "response":response[:160]})
            return self.send_json(200, {"ok": True})
        if path == "/api/admin-chat":
            if user["role"] not in ("owner", "admin"):
                return self.fail(403, "Staff only")
            message = str(data.get("message", "")).strip()
            if not message or len(message) > 1000:
                return self.fail(400, "Message must be 1-1000 characters")
            with LOCK, db_open() as db:
                db.execute("INSERT INTO admin_chat(user_id,message) VALUES(?,?)", (user["id"], message))
            return self.send_json(200, {"ok": True})
        if path in ("/api/ranks/remove-admin", "/api/ranks/remove-creator"):
            if not staff_owner_access(user):
                return self.fail(403, "Owner only")
            rank = path.rsplit("-", 1)[1]
            username = str(data.get("username", "")).strip()
            with LOCK, db_open() as db:
                target = db.execute("SELECT id,role,username FROM users WHERE lower(username)=lower(?)", (username,)).fetchone()
                if not target:
                    return self.fail(404, "Player not found")
                if target["role"] == "owner":
                    return self.fail(403, "Owner rank cannot be removed")
                if target["role"] != rank:
                    return self.fail(409, f"Player does not have the {rank.upper()} rank")
                db.execute("UPDATE users SET role='player' WHERE id=? AND role=?", (target["id"], rank))
                staff_audit(db,user["id"],"role.demote",target["id"],{"role":"player"})
            return self.send_json(200, {"ok": True, "username": target["username"]})
        if path in ("/api/ranks/add-admin", "/api/ranks/add-creator"):
            if not staff_owner_access(user):
                return self.fail(403, "Owner only")
            rank = path.rsplit("-", 1)[1]
            username = str(data.get("username", "")).strip()
            if not username or len(username) > 32:
                return self.fail(400, "Enter a valid player nickname")
            with LOCK, db_open() as db:
                target = db.execute("SELECT id,role,username FROM users WHERE lower(username)=lower(?)", (username,)).fetchone()
                if not target:
                    return self.fail(404, "Player not found. They must register first.")
                if target["role"] == "owner":
                    return self.fail(403, "Owner role cannot be changed")
                if target["role"] == rank:
                    return self.fail(409, f"This player already has the {rank.upper()} rank")
                if target["role"] == "admin":
                    return self.fail(409, "Remove the ADMIN rank first")
                db.execute("UPDATE users SET role=? WHERE id=? AND role=?", (rank, target["id"], target["role"]))
                staff_audit(db,user["id"],"role.promote",target["id"],{"role":rank})
            return self.send_json(200, {"ok": True, "username": target["username"], "role": rank})
        if path == "/api/role":
            if not staff_owner_access(user):
                return self.fail(403, "Only owner can change roles")
            uid, role = data.get("id"), data.get("role")
            if type(uid) is not int or uid == user["id"] or role not in ("admin", "player"):
                return self.fail(400, "Invalid role change")
            with LOCK, db_open() as db:
                target = db.execute("SELECT role FROM users WHERE id=?", (uid,)).fetchone()
                if not target or target["role"] == "owner":
                    return self.fail(403, "Cannot change owner")
                db.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
                if role=="player":
                    db.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
                staff_audit(db,user["id"],"role.set",uid,
                            {"before":target["role"],"after":role})
            return self.send_json(200, {"ok": True})
        if path == "/api/blackjack":
            action=data.get("action")
            if action not in ("deal","hit","stand"):
                return self.fail(400,"Invalid blackjack action")
            uid=user["id"]
            with LOCK, db_open() as db:
                hand=BLACKJACK_HANDS.get(uid)
                if action=="deal":
                    if staff_setting(db, "games_paused") == "1":
                        return self.fail(409, "Games are temporarily paused")
                    if hand:return self.fail(409,"Finish your current hand first")
                    amount=data.get("amount")
                    if type(amount) is not int or not 1<=amount<=MAX_BET:
                        return self.fail(400,"Bet must be between 1 and 3B")
                    row=db.execute("SELECT balance FROM users WHERE id=?",(uid,)).fetchone()
                    if not row or amount>row["balance"]:
                        return self.fail(400,"Not enough balance")
                    db.execute("UPDATE users SET balance=balance-? WHERE id=?",(amount,uid))
                    hand={"amount":amount,"player":[bj_card(),bj_card()],"dealer":[bj_card(),bj_card()],"all_in":amount==row["balance"]}
                    BLACKJACK_HANDS[uid]=hand
                elif not hand:
                    return self.fail(400,"Deal cards first")
                if action=="hit":hand["player"].append(bj_card())
                player_score=bj_score(hand["player"])
                # All-in is an immediate, server-enforced loss even when the initial hand is 21.
                finished=hand["all_in"] or action=="stand" or player_score>=21 or (action=="deal" and player_score==21)
                outcome="playing"
                payout=0
                if finished:
                    if player_score>21 or hand["all_in"]:
                        outcome="lose"
                    else:
                        while bj_score(hand["dealer"])<17:hand["dealer"].append(bj_card())
                        dealer_score=bj_score(hand["dealer"])
                        if dealer_score>21 or player_score>dealer_score:
                            outcome="win";payout=hand["amount"]*2
                        elif player_score==dealer_score:
                            outcome="push";payout=hand["amount"]
                        else:outcome="lose"
                    if payout:db.execute("UPDATE users SET balance=balance+? WHERE id=?",(payout,uid))
                    log_game(db, uid, "blackjack", hand["amount"], payout, outcome,
                             {"player_score": player_score,
                              "dealer_score": bj_score(hand["dealer"]) if hand["dealer"] else 0})
                    del BLACKJACK_HANDS[uid]
                balance=db.execute("SELECT balance FROM users WHERE id=?",(uid,)).fetchone()["balance"]
                hand["table"] = spectate.publish("blackjack", user["username"], {
                    "stake": hand["amount"], "cards": list(hand["player"]),
                    "dealer": list(hand["dealer"]) if finished else [hand["dealer"][0], "🂠"],
                    "outcome": outcome, "score": player_score, "dealer_score": bj_score(hand["dealer"]) if finished else None
                }, hand.get("table"))
                return self.send_json(200,{"player":hand["player"],"dealer":hand["dealer"] if finished else [hand["dealer"][0], "🂠"],"player_score":player_score,"dealer_score":bj_score(hand["dealer"]) if finished else None,"outcome":outcome,"payout":payout,"amount":hand["amount"],"balance":balance,"all_in":hand["all_in"]})
        if path == "/api/game":
            game, amount, choice = data.get("game"), data.get("amount"), data.get("choice")
            if game not in ("coinflip", "dice", "slots", "wheel", "casebattle"):
                return self.fail(400, "Invalid game")
            case_type, rounds = data.get("case"), data.get("rounds")
            if game == "casebattle":
                if not isinstance(case_type, str) or case_type not in CASE_BATTLE_CASES:
                    return self.fail(400, "Choose a valid case")
                if type(rounds) is not int or rounds not in CASE_BATTLE_ROUNDS:
                    return self.fail(400, "Choose 1, 3, 5 or 10 rounds")
            with db_open() as db:
                if staff_setting(db, "games_paused") == "1":
                    return self.fail(409, "Games are temporarily paused")
                chance = staff_win_chance(db)
                if game == "casebattle":
                    selected_price = case_price(db, case_type)
                    amount = selected_price * rounds
            if type(amount) is not int or not 1 <= amount <= MAX_BET:
                return self.fail(400, "Total stake must be between 1 and 3B")
            if game == "coinflip" and choice not in ("heads", "tails"):
                return self.fail(400, "Choose Sonic or Tails")
            if game == "wheel" and choice not in ("red", "black"):
                return self.fail(400, "Choose red or black")
            with LOCK, db_open() as db:
                row = db.execute("SELECT balance FROM users WHERE id=?", (user["id"],)).fetchone()
                if not row or amount > row["balance"]:
                    return self.fail(400, "Not enough balance")
                all_in = amount == row["balance"]
                # Configurable chance is visible to players through /api/rules.
                win = not all_in and secrets.randbelow(100) < chance
                if game == "coinflip":
                    result = choice if win else ("tails" if choice == "heads" else "heads")
                    details = {"result": result}
                elif game == "dice":
                    details = {"roll": secrets.choice([5, 6] if win else [1, 2, 3, 4])}
                elif game == "slots":
                    reels = ["7", "7", "7"] if win else [secrets.choice(["7", "🍒", "💎", "⭐"]) for _ in range(3)]
                    if not win and reels == ["7", "7", "7"]:
                        reels[2] = "⭐"
                    details = {"reels": reels}
                elif game == "casebattle":
                    drops, player_score, bot_score = case_battle_drops(case_type, rounds, win, selected_price)
                    details = {"case": case_type, "case_name": CASE_BATTLE_CASES[case_type]["name"],
                               "case_price": selected_price,
                               "rounds": rounds, "amount": amount, "payout": amount * 2 if win else 0,
                               "reel_seed": secrets.randbits(30), "drops": drops, "player_score": player_score, "bot_score": bot_score}
                else:
                    result = choice if win else ("black" if choice == "red" else "red")
                    details = {"result": result, "pocket": 2*secrets.randbelow(18)+(1 if result=="red" else 2)}
                profit = amount if win else -amount
                db.execute("UPDATE users SET balance=balance+? WHERE id=?", (profit, user["id"]))
                balance = row["balance"] + profit
                log_game(db, user["id"], game, amount, amount*2 if win else 0,
                         "win" if win else "lose",
                         {"case": case_type, "rounds": rounds} if game == "casebattle" else
                         {"choice": choice} if game in ("coinflip", "wheel") else {})
            if game == "wheel":
                spectate.publish(game, user["username"], {"stake": amount, "choice": choice, "result": result, "pocket": details["pocket"]})
            elif game == "casebattle":
                spectate.publish(game, user["username"], {"stake": amount, "case": details["case_name"], "pool":case_battle_pool(case_type, selected_price), "seed":details["reel_seed"], "drops": drops})
            return self.send_json(200, {"win": win, "profit": profit, "balance": balance,
                                        "all_in": all_in, "payout_multiplier": 2, **details})
        return self.fail(404, "Not found")

if __name__ == "__main__":
    setup()
    chess_matches.warm()
    port = int(os.getenv("PORT", "8000"))
    print("DONUT ROYALE running on", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
