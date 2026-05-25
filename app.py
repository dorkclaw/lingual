"""
Lingual — Language Learning Meet Dating
Single-file Flask app with SQLite backend.
"""

import math
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import wraps

import bcrypt
import openai
from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
)
from flask_cors import CORS
from werkzeug.utils import secure_filename

load_dotenv()

app = Flask(__name__, template_folder="templates")
app.secret_key = os.getenv("SECRET_KEY", secrets.token_hex(32))
CORS(app, supports_credentials=True)

DATABASE = "lingual.db"
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

UPLOAD_FOLDER = os.path.join("static", "uploads")
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
MAX_PHOTO_SIZE = 2 * 1024 * 1024  # 2MB

# In-memory typing status: {match_id: {user_id: {"typing": bool, "timer": Timer}}}
typing_status: dict = {}
typing_timers: dict = {}

# SSE listeners for match notifications: {user_id: [yield functions]}
sse_listeners: dict = {}
sse_lock = threading.Lock()


# ── Database helpers ──────────────────────────────────────────────────────────

def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exception: BaseException | None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    """Create tables if they don't exist."""
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            native_lang TEXT NOT NULL DEFAULT 'English',
            learning_lang TEXT NOT NULL DEFAULT 'Spanish',
            proficiency TEXT NOT NULL DEFAULT 'beginner',
            bio TEXT NOT NULL DEFAULT '',
            photo_url TEXT NOT NULL DEFAULT '',
            last_seen TEXT NOT NULL DEFAULT (datetime('now')),
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS swipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swiper_id INTEGER NOT NULL REFERENCES users(id),
            swiped_id INTEGER NOT NULL REFERENCES users(id),
            direction TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(swiper_id, swiped_id)
        );

        CREATE TABLE IF NOT EXISTS matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user1_id INTEGER NOT NULL REFERENCES users(id),
            user2_id INTEGER NOT NULL REFERENCES users(id),
            last_read_user1 INTEGER NOT NULL DEFAULT 0,
            last_read_user2 INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(user1_id, user2_id)
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
            sender_id INTEGER NOT NULL REFERENCES users(id),
            body TEXT NOT NULL,
            corrected_body TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    db.commit()


# ── Auth helpers ───────────────────────────────────────────────────────────────

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated


def get_current_user() -> sqlite3.Row:
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    if user is None:
        raise RuntimeError("User not found")
    return user


# ── Grammar correction ──────────────────────────────────────────────────────────

def correct_text(text: str, target_lang: str) -> str:
    """Use OpenAI to correct text in target language. Returns corrected text."""
    if not OPENAI_API_KEY:
        return text  # No API key = passthrough

    client = openai.OpenAI(api_key=OPENAI_API_KEY)
    try:
        response = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"You are a friendly grammar tutor helping someone learn {target_lang}. "
                        "Correct their message. Return ONLY the corrected sentence in {target_lang}, "
                        "nothing else. Keep the same meaning. If it's already correct, return it unchanged. "
                        "Be playful, not clinical. Format: `original → corrected` or just the corrected text."
                    ),
                },
                {"role": "user", "content": text},
            ],
            max_tokens=200,
        )
        return (response.choices[0].message.content or text).strip()
    except Exception:
        return text


# ── Language data ─────────────────────────────────────────────────────────────

LANGUAGES = [
    ("Spanish", "🇪🇸"),
    ("French", "🇫🇷"),
    ("German", "🇩🇪"),
    ("Italian", "🇮🇹"),
    ("Portuguese", "🇵🇹"),
    ("Japanese", "🇯🇵"),
    ("Korean", "🇰🇷"),
    ("Mandarin Chinese", "🇨🇳"),
    ("Russian", "🇷🇺"),
    ("Arabic", "🇸🇦"),
    ("Dutch", "🇳🇱"),
    ("Swedish", "🇸🇪"),
    ("English", "🇬🇧"),
]

PROFICIENCIES = ["beginner", "intermediate", "advanced"]


# ─────────────────────────────────────────────────────────────────────────────
# PAGES (HTML templates)
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    if "user_id" in session:
        return render_template("dashboard.html", languages=LANGUAGES, proficiencies=PROFICIENCIES)
    return render_template("index.html", languages=LANGUAGES)


@app.route("/register", methods=["POST"])
def register():
    if request.is_json:
        data = request.get_json()
    else:
        data = request.form
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    name = data.get("name", "").strip()
    native_lang = data.get("native_lang", "English")
    learning_lang = data.get("learning_lang", "Spanish")
    proficiency = data.get("proficiency", "beginner")

    if not email or not password or not name:
        return jsonify({"error": "All fields required"}), 400

    db = get_db()
    existing = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if existing:
        return jsonify({"error": "Email already registered"}), 400

    db.execute(
        "INSERT INTO users (name, email, password_hash, native_lang, learning_lang, proficiency) VALUES (?, ?, ?, ?, ?, ?)",
        (name, email, hash_password(password), native_lang, learning_lang, proficiency),
    )
    db.commit()
    user = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    session["user_id"] = user["id"]
    return jsonify({"success": True})


@app.route("/login", methods=["POST"])
def login():
    if request.is_json:
        data = request.get_json()
    else:
        data = request.form
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not user or not verify_password(password, user["password_hash"]):
        return jsonify({"error": "Invalid credentials"}), 401

    session["user_id"] = user["id"]
    return jsonify({"success": True})


@app.route("/logout")
def logout():
    session.pop("user_id", None)
    return redirect("/")


@app.route("/api/profile")
@login_required
def api_profile():
    user = get_current_user()
    return jsonify(dict(user))


@app.route("/api/profile", methods=["PUT"])
@login_required
def api_update_profile():
    data = request.get_json() or {}
    db = get_db()
    fields = []
    values = []
    allowed = ["name", "bio", "native_lang", "learning_lang", "proficiency", "photo_url"]
    for field in allowed:
        if field in data:
            fields.append(f"{field} = ?")
            values.append(data[field])
    if fields:
        values.append(session["user_id"])
        db.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values)
        db.commit()
    return jsonify({"success": True})


# ── Photo upload ──────────────────────────────────────────────────────────────

@app.route("/api/upload-photo", methods=["POST"])
@login_required
def api_upload_photo():
    if "photo" not in request.files:
        return jsonify({"error": "No photo field"}), 400

    file = request.files["photo"]
    if file.filename == "":
        return jsonify({"error": "No file selected"}), 400

    filename = file.filename or ""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        return jsonify({"error": "Invalid file type. Use jpg, png, or webp."}), 400

    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size > MAX_PHOTO_SIZE:
        return jsonify({"error": "File too large. Max 2MB."}), 400

    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    timestamp = int(time.time())
    filename = f"{session['user_id']}_{timestamp}.{ext}"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    file.save(filepath)

    url = f"/static/uploads/{filename}"
    db = get_db()
    db.execute("UPDATE users SET photo_url = ? WHERE id = ?", (url, session["user_id"]))
    db.commit()

    return jsonify({"photo_url": url})


# ── Heartbeat / online status ────────────────────────────────────────────────

@app.route("/api/heartbeat", methods=["POST"])
@login_required
def api_heartbeat():
    db = get_db()
    db.execute("UPDATE users SET last_seen = datetime('now') WHERE id = ?", (session["user_id"],))
    db.commit()
    return jsonify({"ok": True})


# ── Discovery ─────────────────────────────────────────────────────────────────

@app.route("/api/discover")
@login_required
def api_discover():
    db = get_db()
    user = get_current_user()

    seen_ids = db.execute(
        "SELECT swiped_id FROM swipes WHERE swiper_id = ?", (user["id"],)
    ).fetchall()
    seen_ids = [r["swiped_id"] for r in seen_ids] + [user["id"]]

    placeholders = ",".join("?" * len(seen_ids)) or "?"
    rows = db.execute(
        f"""
        SELECT id, name, native_lang, learning_lang, proficiency, bio, photo_url FROM users
        WHERE id NOT IN ({placeholders})
        ORDER BY
            CASE WHEN learning_lang = ? THEN 0 ELSE 1 END,
            RANDOM()
        LIMIT 20
        """,
        seen_ids + [user["learning_lang"]],
    ).fetchall()

    profiles = [dict(r) for r in rows]
    return jsonify(profiles)


@app.route("/api/swipe", methods=["POST"])
@login_required
def api_swipe():
    data = request.get_json()
    target_id = data.get("target_id")
    direction = data.get("direction")  # "like" or "pass"

    if direction not in ("like", "pass"):
        return jsonify({"error": "Invalid direction"}), 400

    db = get_db()
    swiper_id = session["user_id"]

    db.execute(
        "INSERT OR IGNORE INTO swipes (swiper_id, swiped_id, direction) VALUES (?, ?, ?)",
        (swiper_id, target_id, direction),
    )
    db.commit()

    if direction == "like":
        mutual = db.execute(
            "SELECT id FROM swipes WHERE swiper_id = ? AND swiped_id = ? AND direction = 'like'",
            (target_id, swiper_id),
        ).fetchone()
        if mutual:
            u1, u2 = sorted([swiper_id, target_id])
            db.execute(
                "INSERT OR IGNORE INTO matches (user1_id, user2_id) VALUES (?, ?)",
                (u1, u2),
            )
            db.commit()
            # Notify via SSE
            with sse_lock:
                if target_id in sse_listeners:
                    for yield_fn in sse_listeners[target_id]:
                        try:
                            yield_fn(f"event: match\ndata: {{\"type\":\"new_match\",\"from_id\":{swiper_id}}}\n\n")
                        except Exception:
                            pass
            return jsonify({"matched": True})

    return jsonify({"matched": False})


# ── Matches ────────────────────────────────────────────────────────────────────

@app.route("/api/matches")
@login_required
def api_matches():
    db = get_db()
    user_id = session["user_id"]

    rows = db.execute(
        """
        SELECT m.id, m.created_at,
               CASE WHEN m.user1_id = ? THEN m.user2_id ELSE m.user1_id END AS other_id,
               u.name, u.learning_lang, u.proficiency, u.bio, u.photo_url,
               u.last_seen,
               (SELECT COUNT(*) FROM messages WHERE match_id = m.id
                 AND sender_id != ? AND id > COALESCE(
                   CASE WHEN m.user1_id = ? THEN m.last_read_user1 ELSE m.last_read_user2 END, 0)
               ) AS unread_count
        FROM matches m
        JOIN users u ON u.id = CASE WHEN m.user1_id = ? THEN m.user2_id ELSE m.user1_id END
        WHERE m.user1_id = ? OR m.user2_id = ?
        ORDER BY m.created_at DESC
        """,
        (user_id, user_id, user_id, user_id, user_id, user_id),
    ).fetchall()

    matches_data = []
    for r in rows:
        d = dict(r)
        last_seen = datetime.fromisoformat(d["last_seen"]) if d["last_seen"] else datetime.min
        d["online"] = (datetime.now() - last_seen).total_seconds() < 120
        d.pop("last_seen", None)
        matches_data.append(d)

    return jsonify(matches_data)


@app.route("/api/matches/<int:match_id>", methods=["DELETE"])
@login_required
def api_unmatch(match_id: int):
    db = get_db()
    user_id = session["user_id"]
    db.execute(
        "DELETE FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
        (match_id, user_id, user_id),
    )
    db.commit()
    return jsonify({"success": True})


# ── Typing indicators ──────────────────────────────────────────────────────────

@app.route("/api/chat/<int:match_id>/typing", methods=["POST"])
@login_required
def api_typing_post(match_id: int):
    data = request.get_json()
    typing = bool(data.get("typing", False))
    user_id = session["user_id"]

    if match_id not in typing_status:
        typing_status[match_id] = {}
    typing_status[match_id][user_id] = typing

    # Cancel existing timer
    key = f"{match_id}:{user_id}"
    if key in typing_timers:
        typing_timers[key].cancel()
        del typing_timers[key]

    # Auto-expire after 5 seconds
    if typing:
        timer = threading.Timer(5.0, lambda: expire_typing(match_id, user_id))
        typing_timers[key] = timer
        timer.start()

    return jsonify({"ok": True})


def expire_typing(match_id: int, user_id: int):
    if match_id in typing_status and user_id in typing_status[match_id]:
        typing_status[match_id][user_id] = False
    key = f"{match_id}:{user_id}"
    if key in typing_timers:
        del typing_timers[key]


@app.route("/api/chat/<int:match_id>/typing", methods=["GET"])
@login_required
def api_typing_get(match_id: int):
    db = get_db()
    user_id = session["user_id"]
    match = db.execute(
        "SELECT * FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
        (match_id, user_id, user_id),
    ).fetchone()
    if not match:
        return jsonify({"error": "Not found"}), 404

    other_id = match["user2_id"] if match["user1_id"] == user_id else match["user1_id"]
    is_typing = (
        match_id in typing_status
        and other_id in typing_status[match_id]
        and typing_status[match_id][other_id]
    )
    return jsonify({"typing": is_typing})


# ── Read receipts ──────────────────────────────────────────────────────────────

@app.route("/api/chat/<int:match_id>/read", methods=["POST"])
@login_required
def api_read_post(match_id: int):
    data = request.get_json()
    last_read_id = int(data.get("last_read_id", 0))
    user_id = session["user_id"]

    db = get_db()
    match = db.execute(
        "SELECT * FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
        (match_id, user_id, user_id),
    ).fetchone()
    if not match:
        return jsonify({"error": "Not found"}), 404

    if match["user1_id"] == user_id:
        db.execute(
            "UPDATE matches SET last_read_user1 = ? WHERE id = ?",
            (last_read_id, match_id),
        )
    else:
        db.execute(
            "UPDATE matches SET last_read_user2 = ? WHERE id = ?",
            (last_read_id, match_id),
        )
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/chat/<int:match_id>/read", methods=["GET"])
@login_required
def api_read_get(match_id: int):
    db = get_db()
    user_id = session["user_id"]
    match = db.execute(
        "SELECT * FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
        (match_id, user_id, user_id),
    ).fetchone()
    if not match:
        return jsonify({"error": "Not found"}), 404

    if match["user1_id"] == user_id:
        return jsonify({
            "last_read_me": match["last_read_user2"],
            "last_read_them": match["last_read_user1"],
        })
    else:
        return jsonify({
            "last_read_me": match["last_read_user1"],
            "last_read_them": match["last_read_user2"],
        })


# ── Chat ───────────────────────────────────────────────────────────────────────

@app.route("/api/chat/<int:match_id>/messages")
@login_required
def api_messages(match_id: int):
    db = get_db()
    user_id = session["user_id"]

    match = db.execute(
        "SELECT * FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
        (match_id, user_id, user_id),
    ).fetchone()
    if not match:
        return jsonify({"error": "Not found"}), 404

    rows = db.execute(
        "SELECT * FROM messages WHERE match_id = ? ORDER BY created_at ASC",
        (match_id,),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/chat/<int:match_id>/messages", methods=["POST"])
@login_required
def api_send_message(match_id: int):
    data = request.get_json()
    body = data.get("body", "").strip()
    if not body:
        return jsonify({"error": "Empty message"}), 400

    db = get_db()
    user_id = session["user_id"]

    match = db.execute(
        "SELECT * FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
        (match_id, user_id, user_id),
    ).fetchone()
    if not match:
        return jsonify({"error": "Not found"}), 404

    other_id = match["user2_id"] if match["user1_id"] == user_id else match["user1_id"]
    other_user = db.execute("SELECT learning_lang FROM users WHERE id = ?", (other_id,)).fetchone()
    target_lang = other_user["learning_lang"] if other_user else "Spanish"

    corrected = correct_text(body, target_lang)

    db.execute(
        "INSERT INTO messages (match_id, sender_id, body, corrected_body) VALUES (?, ?, ?, ?)",
        (match_id, user_id, body, corrected),
    )
    db.commit()

    msg = db.execute(
        "SELECT * FROM messages WHERE id = last_insert_rowid()"
    ).fetchone()
    return jsonify(dict(msg))


# ── SSE stream for real-time chat ─────────────────────────────────────────────

@app.route("/api/chat/<int:match_id>/stream")
@login_required
def api_chat_stream(match_id: int):
    db = get_db()
    user_id = session["user_id"]

    match = db.execute(
        "SELECT * FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
        (match_id, user_id, user_id),
    ).fetchone()
    if not match:
        return jsonify({"error": "Not found"}), 404

    last_id = int(request.args.get("last_id", 0))

    @stream_with_context
    def event_stream():
        import time

        while True:
            db2 = sqlite3.connect(DATABASE)
            db2.row_factory = sqlite3.Row
            rows = db2.execute(
                "SELECT * FROM messages WHERE match_id = ? AND id > ? ORDER BY id ASC",
                (match_id, last_id),
            ).fetchall()
            db2.close()
            for row in rows:
                yield f"data: {dict(row)}\n\n"
                last_id = row["id"]
            time.sleep(2)

    return Response(stream_with_context(event_stream()), mimetype='text/event-stream', headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


# ── SSE for match/event notifications ──────────────────────────────────────────

@app.route("/api/events")
@login_required
def api_events():
    user_id = session["user_id"]

    @stream_with_context
    def event_stream():
        with sse_lock:
            if user_id not in sse_listeners:
                sse_listeners[user_id] = []
            listeners = sse_listeners[user_id]

        import time

        while True:
            time.sleep(5)
            # Check for new matches
            db2 = sqlite3.connect(DATABASE)
            db2.row_factory = sqlite3.Row
            latest = db2.execute(
                """
                SELECT m.id, m.created_at,
                       CASE WHEN m.user1_id = ? THEN m.user2_id ELSE m.user1_id END AS other_id,
                       u.name, u.photo_url
                FROM matches m
                JOIN users u ON u.id = CASE WHEN m.user1_id = ? THEN m.user2_id ELSE m.user1_id END
                WHERE m.user1_id = ? OR m.user2_id = ?
                ORDER BY m.created_at DESC
                LIMIT 1
                """,
                (user_id, user_id, user_id, user_id),
            ).fetchone()
            db2.close()
            if latest:
                yield f"data: {dict(latest)}\n\n"

    return Response(stream_with_context(event_stream()), mimetype='text/event-stream', headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


# ── Notifications ──────────────────────────────────────────────────────────────

@app.route("/api/notifications")
@login_required
def api_notifications():
    db = get_db()
    user_id = session["user_id"]

    # Count unseen new matches + unread messages
    rows = db.execute(
        """
        SELECT m.id AS match_id,
               (SELECT COUNT(*) FROM messages WHERE match_id = m.id
                 AND sender_id != ? AND id > COALESCE(
                   CASE WHEN m.user1_id = ? THEN m.last_read_user1 ELSE m.last_read_user2 END, 0)
               ) AS unread_count
        FROM matches m
        WHERE m.user1_id = ? OR m.user2_id = ?
        """,
        (user_id, user_id, user_id, user_id),
    ).fetchall()

    total = sum(r["unread_count"] for r in rows)
    return jsonify({"unread": total, "matches": [dict(r) for r in rows]})


@app.route("/api/notifications/read", methods=["POST"])
@login_required
def api_notifications_read():
    db = get_db()
    user_id = session["user_id"]
    data = request.get_json() or {}
    match_id = data.get("match_id")

    if match_id:
        # Mark all messages as read for a specific match
        match = db.execute(
            "SELECT * FROM matches WHERE id = ? AND (user1_id = ? OR user2_id = ?)",
            (match_id, user_id, user_id),
        ).fetchone()
        if match:
            last_msg = db.execute(
                "SELECT MAX(id) AS mid FROM messages WHERE match_id = ?",
                (match_id,),
            ).fetchone()
            mid = last_msg["mid"] or 0 if last_msg else 0
            if match["user1_id"] == user_id:
                db.execute(
                    "UPDATE matches SET last_read_user1 = ? WHERE id = ?",
                    (mid, match_id),
                )
            else:
                db.execute(
                    "UPDATE matches SET last_read_user2 = ? WHERE id = ?",
                    (mid, match_id),
                )
            db.commit()
    return jsonify({"ok": True})


# ── Seed demo data ─────────────────────────────────────────────────────────────

@app.route("/api/seed", methods=["POST"])
def seed():
    """Seed demo profiles for testing. Call once."""
    db = get_db()

    demo_users = [
        ("María García", "maria@example.com", "Spanish", "English", "intermediate", "Hola! Let's practice together ☕"),
        ("Luca Rossi", "luca@example.com", "Italian", "English", "beginner", "Ciao! Learning English, love pizza 🍕"),
        ("Yuki Tanaka", "yuki@example.com", "Japanese", "Spanish", "advanced", "日系企业在西班牙工作，需要练习西班牙语"),
        ("Anaïs Dubois", "anais@example.com", "French", "German", "intermediate", "Parlez-vous français? Let's chat! 🇫🇷"),
        ("Hans Müller", "hans@example.com", "German", "Japanese", "beginner", "こんにちは！Ich lerne Japanisch"),
        ("Sofia Costa", "sofia@example.com", "Portuguese", "Korean", "beginner", "안녕하세요! Learning Korean 🇰🇷"),
        ("Emma Wilson", "emma@example.com", "English", "French", "intermediate", "Je veux améliorer mon français! 🇫🇷"),
        ("Carlos Ruiz", "carlos@example.com", "Spanish", "Mandarin Chinese", "advanced", "学习中文，很有意思！"),
    ]

    for name, email, native, learning, prof, bio in demo_users:
        existing = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if not existing:
            db.execute(
                "INSERT INTO users (name, email, password_hash, native_lang, learning_lang, proficiency, bio) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, email, hash_password("demo123"), native, learning, prof, bio),
            )
    db.commit()
    return jsonify({"seeded": True})


if __name__ == "__main__":
    with app.app_context():
        init_db()
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    app.run(host="0.0.0.0", port=5000, debug=True)