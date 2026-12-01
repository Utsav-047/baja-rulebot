import os
import re
import json
import hashlib
import secrets
from urllib.parse import urlparse
from dotenv import load_dotenv
import mysql.connector
from mysql.connector import pooling

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
load_dotenv()


# ==============================================================================
# Database Connection Helper
# ==============================================================================

_connection_pool = None


def get_pool():
    """
    Initialize and cache a shared MySQL connection pool (size=10).
    Reuses open TCP connections across queries to minimize handshake latency.
    """
    global _connection_pool
    if _connection_pool is None:
        database_url = os.getenv("DATABASE_URL") or os.getenv("MYSQL_URL")
        if database_url:
            parsed = urlparse(database_url)
            db_config = {
                "host": parsed.hostname or "localhost",
                "port": parsed.port or 3306,
                "user": parsed.username or "root",
                "password": parsed.password or "",
                "database": parsed.path.lstrip("/") or "baja_rulebot"
            }
        else:
            db_config = {
                "host": os.getenv("MYSQLHOST") or os.getenv("MYSQL_HOST") or "localhost",
                "port": int(os.getenv("MYSQLPORT") or os.getenv("MYSQL_PORT") or 3306),
                "user": os.getenv("MYSQLUSER") or os.getenv("MYSQL_USER") or "root",
                "password": os.getenv("MYSQLPASSWORD") or os.getenv("MYSQL_PASSWORD") or "",
                "database": os.getenv("MYSQLDATABASE") or os.getenv("MYSQL_DATABASE") or "baja_rulebot"
            }
        
        # Automatically enable SSL for cloud providers (TiDB Cloud, Aiven, PlanetScale)
        if "tidbcloud.com" in db_config["host"] or os.getenv("MYSQL_SSL", "false").lower() in ("true", "1"):
            db_config["ssl_disabled"] = False
            db_config["ssl_verify_cert"] = False
            db_config["ssl_verify_identity"] = False

        try:
            _connection_pool = pooling.MySQLConnectionPool(
                pool_name="baja_rulebot_pool",
                pool_size=10,
                pool_reset_session=True,
                **db_config
            )
            print("[Database Pool] Initialized MySQL Connection Pool (size=10)")
        except Exception as e:
            print(f"[Database Pool Error] {e}")
            return None
    return _connection_pool


def get_connection():
    """
    Acquire an active database connection from the pool, with seamless
    fallback to a direct connection if the pool is saturated or uninitialized.
    """
    pool = get_pool()
    if pool is not None:
        try:
            return pool.get_connection()
        except Exception:
            pass

    # Direct fallback
    database_url = os.getenv("DATABASE_URL") or os.getenv("MYSQL_URL")
    if database_url:
        parsed = urlparse(database_url)
        host = parsed.hostname or "localhost"
        extra = {}
        if "tidbcloud.com" in host or os.getenv("MYSQL_SSL", "false").lower() in ("true", "1"):
            extra = {"ssl_disabled": False, "ssl_verify_cert": False, "ssl_verify_identity": False}
        return mysql.connector.connect(
            host=host,
            port=parsed.port or 3306,
            user=parsed.username or "root",
            password=parsed.password or "",
            database=parsed.path.lstrip("/") or "baja_rulebot",
            **extra
        )

    host = os.getenv("MYSQLHOST") or os.getenv("MYSQL_HOST") or "localhost"
    extra = {}
    if "tidbcloud.com" in host or os.getenv("MYSQL_SSL", "false").lower() in ("true", "1"):
        extra = {"ssl_disabled": False, "ssl_verify_cert": False, "ssl_verify_identity": False}
    return mysql.connector.connect(
        host=host,
        port=int(os.getenv("MYSQLPORT") or os.getenv("MYSQL_PORT") or 3306),
        user=os.getenv("MYSQLUSER") or os.getenv("MYSQL_USER") or "root",
        password=os.getenv("MYSQLPASSWORD") or os.getenv("MYSQL_PASSWORD") or "",
        database=os.getenv("MYSQLDATABASE") or os.getenv("MYSQL_DATABASE") or "baja_rulebot",
        **extra
    )


# ==============================================================================
# Database Schema Initialization
# ==============================================================================

def init_db():
    """
    Ensure all necessary tables exist in the database upon application startup.
    """
    try:
        conn = get_connection()
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INT AUTO_INCREMENT PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                email VARCHAR(255) NOT NULL UNIQUE,
                password VARCHAR(255) NOT NULL,
                role VARCHAR(100) NOT NULL,
                team VARCHAR(255) NOT NULL,
                is_admin TINYINT(1) DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_history (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT NOT NULL,
                question TEXT NOT NULL,
                answer LONGTEXT NOT NULL,
                feedback VARCHAR(50) DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rulebooks (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT DEFAULT NULL,
                filename VARCHAR(255) NOT NULL,
                filepath VARCHAR(500) NOT NULL,
                is_global TINYINT(1) DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rulebook_chunks (
                id INT AUTO_INCREMENT PRIMARY KEY,
                chunk_text LONGTEXT NOT NULL,
                chunk_index INT NOT NULL,
                user_id INT DEFAULT NULL,
                INDEX idx_chunks_user_id (user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        # Non-destructive migration for existing rulebook_chunks tables
        try:
            cursor.execute("ALTER TABLE rulebook_chunks ADD COLUMN user_id INT DEFAULT NULL")
        except Exception:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS password_otp (
                id INT AUTO_INCREMENT PRIMARY KEY,
                email VARCHAR(255) NOT NULL,
                otp VARCHAR(10) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS checklists (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT NOT NULL,
                category VARCHAR(255) NOT NULL,
                items JSON NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_audit_logs (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT DEFAULT NULL,
                ip_address VARCHAR(45) NOT NULL,
                user_agent VARCHAR(500) DEFAULT NULL,
                method VARCHAR(10) NOT NULL,
                endpoint VARCHAR(255) NOT NULL,
                action VARCHAR(100) NOT NULL,
                status_code INT NOT NULL,
                execution_time_ms FLOAT DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_user_id (user_id),
                INDEX idx_ip_address (ip_address),
                INDEX idx_created_at (created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """)

        conn.commit()
        cursor.close()
        conn.close()
        try:
            print("✅ Database tables verified and initialized successfully.")
        except Exception:
            print("[DB] Database tables verified and initialized successfully.")
    except Exception as e:
        try:
            print(f"⚠️ Database initialization notice: {e}")
        except Exception:
            print(f"[DB Notice] {e}")


# ==============================================================================
# Cryptographic Password Hashing & Verification
# ==============================================================================

def hash_password(plain_password: str) -> str:
    """
    Hash a password using PBKDF2-HMAC-SHA256 with 100,000 iterations and a unique salt.
    Format: pbkdf2:sha256:100000$salt$hash
    """
    salt = secrets.token_hex(16)
    iterations = 100_000
    key = hashlib.pbkdf2_hmac(
        'sha256',
        plain_password.encode('utf-8'),
        salt.encode('utf-8'),
        iterations
    )
    return f"pbkdf2:sha256:{iterations}${salt}${key.hex()}"


def verify_password(plain_password: str, stored_password: str) -> bool:
    """
    Verify a plaintext password against a stored hash string.
    Supports backward compatibility for legacy plaintext records.
    """
    if not stored_password:
        return False

    if stored_password.startswith("pbkdf2:sha256:"):
        try:
            parts = stored_password.split("$")
            iterations = int(parts[0].split(":")[-1])
            salt = parts[1]
            original_hash = parts[2]
            key = hashlib.pbkdf2_hmac(
                'sha256',
                plain_password.encode('utf-8'),
                salt.encode('utf-8'),
                iterations
            )
            return secrets.compare_digest(key.hex(), original_hash)
        except Exception:
            return False

    # Fallback to direct comparison for legacy unhashed entries
    return stored_password == plain_password


# ==============================================================================
# User Management & Authentication
# ==============================================================================

def register_user(name, email, password, role, team):
    """
    Register a new user with secure password hashing.
    """
    conn = get_connection()
    cursor = conn.cursor()
    try:
        hashed_pwd = hash_password(password)
        cursor.execute(
            "INSERT INTO users (name, email, password, role, team) VALUES (%s, %s, %s, %s, %s)",
            (name, email, hashed_pwd, role, team)
        )
        conn.commit()
        user_id = cursor.lastrowid
        cursor.close()
        conn.close()
        return user_id
    except Exception as e:
        print(f"Registration error: {e}")
        cursor.close()
        conn.close()
        return None


def login_user(email, password):
    """
    Authenticate user by verifying credentials against stored hash.
    Automatically upgrades legacy plaintext passwords to hashed format upon login.
    """
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT id, name, role, team, is_admin, password FROM users WHERE email = %s",
            (email,)
        )
        user = cursor.fetchone()
        if user:
            user_id, name, role, team, is_admin, stored_password = user
            if verify_password(password, stored_password):
                # Upgrade legacy unhashed password if needed
                if not str(stored_password).startswith("pbkdf2:sha256:"):
                    try:
                        new_hashed = hash_password(password)
                        cursor.execute("UPDATE users SET password = %s WHERE id = %s", (new_hashed, user_id))
                        conn.commit()
                    except Exception as upgrade_err:
                        print(f"Password auto-upgrade error: {upgrade_err}")

                cursor.close()
                conn.close()
                return (user_id, name, role, team, is_admin)

        cursor.close()
        conn.close()
        return None
    except Exception as e:
        print(f"Login error: {e}")
        cursor.close()
        conn.close()
        return None


def get_all_users():
    """
    Retrieve all registered users (for admin panel).
    """
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, name, email, role, team, created_at FROM users ORDER BY created_at DESC")
    users = cursor.fetchall()
    cursor.close()
    conn.close()
    return users


# ==============================================================================
# Chat History & Feedback
# ==============================================================================

def save_chat_history(user_id, question, answer):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO chat_history (user_id, question, answer) VALUES (%s, %s, %s)",
        (user_id, question, answer)
    )
    conn.commit()
    chat_id = cursor.lastrowid
    cursor.close()
    conn.close()
    return chat_id


def save_feedback(chat_id, feedback):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE chat_history SET feedback = %s WHERE id = %s",
        (feedback, chat_id)
    )
    conn.commit()
    cursor.close()
    conn.close()


def get_chat_history(user_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, question, answer, feedback, created_at FROM chat_history WHERE user_id = %s ORDER BY created_at DESC",
        (user_id,)
    )
    results = cursor.fetchall()
    cursor.close()
    conn.close()
    return results


def get_all_chats():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT c.id, u.id, u.name, u.email, u.role, u.team, "
        "c.question, c.answer, c.feedback, c.created_at "
        "FROM chat_history c JOIN users u ON c.user_id = u.id "
        "ORDER BY c.created_at DESC"
    )
    chats = cursor.fetchall()
    cursor.close()
    conn.close()
    return chats


# ==============================================================================
# ChromaDB Vector Store & Embeddings (Lazy Loaded)
# ==============================================================================

_embedding_model = None
_chroma_client = None
_collection = None
_vector_available = True


def get_vector_store():
    """Lazy-load ChromaDB and embedding model to ensure resilient startup."""
    global _embedding_model, _chroma_client, _collection, _vector_available
    if not _vector_available:
        return None, None

    if _collection is None:
        try:
            import chromadb
            from sentence_transformers import SentenceTransformer
            _embedding_model = SentenceTransformer("all-MiniLM-L6-v2")
            _chroma_client = chromadb.PersistentClient(path="./chroma_db")
            _collection = _chroma_client.get_or_create_collection("rulebook_chunks")
        except Exception as e:
            _vector_available = False
            try:
                print(f"[Vector Engine Notice] {e}")
            except Exception:
                pass
            return None, None
    return _embedding_model, _collection


_STOPWORDS = {
    "what", "when", "where", "which", "whom", "whose", "with", "from", "that", "this",
    "these", "those", "have", "does", "doing", "done", "about", "into", "your", "there",
    "their", "they", "them", "then", "than", "should", "could", "would", "will", "shall",
    "must", "been", "being", "were", "here", "only", "also", "very", "more", "most",
    "some", "such", "rule", "rules", "baja", "saeindia", "tell", "explain", "give", "list"
}
_DOMAIN_SHORT_TOKENS = {
    "hv", "lv", "ev", "ic", "od", "wt", "id", "ts", "glv", "bms", "imd", "ams",
    "ses", "iia", "4wd", "awd", "ecu", "soc", "led", "rpm", "kill"
}


def _score_chunks_by_keywords(question: str, chunk_rows: list, top_n: int = 6) -> list:
    """
    Score chunks using punctuation-stripped keyword matching, bigram phrase bonuses,
    term-frequency weighting, and Table-of-Contents dot-leader penalties.
    """
    if not chunk_rows:
        return []

    tokens = re.findall(r"[a-z0-9]+(?:\.[0-9]+)*", question.lower())
    keywords = [t for t in tokens if (len(t) > 3 and t not in _STOPWORDS) or t in _DOMAIN_SHORT_TOKENS]
    keywords = list(dict.fromkeys(keywords))

    if not keywords:
        return [row[0] if isinstance(row, (tuple, list)) else row for row in chunk_rows[:top_n]]

    phrases = [f"{keywords[i]} {keywords[i + 1]}" for i in range(len(keywords) - 1)]

    scored = []
    for row in chunk_rows:
        chunk = row[0] if isinstance(row, (tuple, list)) else row
        cl = chunk.lower()

        distinct_hits = 0
        freq_score = 0
        for kw in keywords:
            cnt = cl.count(kw)
            if cnt > 0:
                distinct_hits += 1
                freq_score += min(cnt, 4)

        if distinct_hits == 0:
            continue

        phrase_hits = sum(1 for p in phrases if p in cl)
        toc_penalty = 8 if cl.count(".....") >= 3 else 0
        total_score = (distinct_hits * 10) + (phrase_hits * 12) + freq_score - toc_penalty
        scored.append((total_score, chunk))

    scored.sort(reverse=True, key=lambda x: x[0])
    return [chunk for _, chunk in scored[:top_n]]


def save_chunks(chunks, user_id=None):
    """
    Persist rulebook chunks into MySQL.
    Global rulebook chunks are stored with user_id=NULL; personal user uploads
    are isolated by user_id so they never overwrite the global BAJA rulebook.
    """
    scope_uid = user_id if (user_id is not None and int(user_id) > 0) else None
    conn = get_connection()
    cursor = conn.cursor()
    if scope_uid is None:
        cursor.execute("DELETE FROM rulebook_chunks WHERE user_id IS NULL")
    else:
        cursor.execute("DELETE FROM rulebook_chunks WHERE user_id = %s", (scope_uid,))

    if chunks:
        rows = [(chunk, i, scope_uid) for i, chunk in enumerate(chunks)]
        cursor.executemany(
            "INSERT INTO rulebook_chunks (chunk_text, chunk_index, user_id) VALUES (%s, %s, %s)",
            rows
        )
    conn.commit()
    cursor.close()
    conn.close()


def save_chunks_to_chroma(chunks):
    """Embed and index global chunks into ChromaDB."""
    model, collection = get_vector_store()
    if collection is None or model is None:
        print("ℹ️ ChromaDB unavailable; indexed into MySQL.")
        return

    try:
        collection.delete(where={"source": "rulebook"})
    except Exception:
        pass

    if chunks:
        embeddings = model.encode(chunks).tolist()
        collection.add(
            documents=chunks,
            embeddings=embeddings,
            ids=[f"chunk_{i}" for i in range(len(chunks))],
            metadatas=[{"source": "rulebook"} for _ in chunks]
        )
        print(f"✅ Saved {len(chunks)} chunks to ChromaDB")


def search_chunks(question, top_n=6, user_id=None):
    """
    Retrieve relevant rulebook chunks.
    Checks user-specific chunks first if present, then ChromaDB vector search,
    and falls back to weighted MySQL keyword/phrase search on global chunks.
    """
    scope_uid = user_id if (user_id is not None and int(user_id) > 0) else None
    if scope_uid is not None:
        personal_hits = search_chunks_mysql(question, top_n=top_n, user_id=scope_uid, strict_user=True)
        if personal_hits:
            return personal_hits

    model, collection = get_vector_store()
    if collection is not None and model is not None:
        try:
            query_embedding = model.encode([question]).tolist()
            results = collection.query(
                query_embeddings=query_embedding,
                n_results=top_n
            )
            docs = results.get("documents", [[]])[0]
            if docs:
                return docs
        except Exception as e:
            print(f"ChromaDB search notice: {e}")

    return search_chunks_mysql(question, top_n=top_n, user_id=None)


def search_chunks_mysql(question, top_n=6, user_id=None, strict_user=False):
    """Weighted keyword and phrase search in MySQL rulebook_chunks table."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        scope_uid = user_id if (user_id is not None and int(user_id) > 0) else None

        if scope_uid is not None:
            cursor.execute(
                "SELECT chunk_text FROM rulebook_chunks WHERE user_id = %s ORDER BY chunk_index ASC",
                (scope_uid,)
            )
            user_rows = cursor.fetchall()
            if user_rows:
                hits = _score_chunks_by_keywords(question, user_rows, top_n=top_n)
                if hits or strict_user:
                    cursor.close()
                    conn.close()
                    return hits

        cursor.execute(
            "SELECT chunk_text FROM rulebook_chunks WHERE user_id IS NULL ORDER BY chunk_index ASC"
        )
        global_rows = cursor.fetchall()
        if not global_rows and not strict_user:
            cursor.execute("SELECT chunk_text FROM rulebook_chunks ORDER BY chunk_index ASC")
            global_rows = cursor.fetchall()

        cursor.close()
        conn.close()
        return _score_chunks_by_keywords(question, global_rows, top_n=top_n)
    except Exception as e:
        print(f"MySQL search fallback error: {e}")
        return []


def get_all_chunks_text(user_id=None):
    """Retrieve concatenated text of indexed global (or user) rulebook chunks from MySQL."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        scope_uid = user_id if (user_id is not None and int(user_id) > 0) else None
        if scope_uid is not None:
            cursor.execute(
                "SELECT chunk_text FROM rulebook_chunks WHERE user_id = %s ORDER BY chunk_index ASC",
                (scope_uid,)
            )
            rows = cursor.fetchall()
            if rows:
                cursor.close()
                conn.close()
                return "\n\n".join([r[0] for r in rows if r[0]])

        cursor.execute(
            "SELECT chunk_text FROM rulebook_chunks WHERE user_id IS NULL ORDER BY chunk_index ASC"
        )
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        if rows:
            return "\n\n".join([r[0] for r in rows if r[0]])
    except Exception as e:
        print(f"[Rulebook Chunks Load Error] {e}")
    return ""


# ==============================================================================
# Rulebook Metadata
# ==============================================================================

def save_rulebook_record(user_id, filename, filepath, is_global=0):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO rulebooks (user_id, filename, filepath, is_global) VALUES (%s, %s, %s, %s)",
        (user_id, filename, filepath, is_global)
    )
    conn.commit()
    cursor.close()
    conn.close()


def get_global_rulebook():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT filename, filepath FROM rulebooks WHERE is_global = 1 ORDER BY id DESC LIMIT 1"
    )
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    return result


def get_user_rulebook(user_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT filename, filepath FROM rulebooks WHERE user_id = %s AND is_global = 0 ORDER BY id DESC LIMIT 1",
        (user_id,)
    )
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    return result


# ==============================================================================
# Password Reset OTP Flow
# ==============================================================================

def save_otp(email, otp):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM password_otp WHERE email = %s", (email,))
    cursor.execute(
        "INSERT INTO password_otp (email, otp) VALUES (%s, %s)",
        (email, otp)
    )
    conn.commit()
    cursor.close()
    conn.close()


def verify_otp(email, otp):
    conn = get_connection()
    cursor = conn.cursor()
    # Only accept OTPs created within the last 10 minutes
    cursor.execute(
        "SELECT otp FROM password_otp WHERE email = %s "
        "AND created_at >= NOW() - INTERVAL 10 MINUTE "
        "ORDER BY created_at DESC LIMIT 1",
        (email,)
    )
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    if result and secrets.compare_digest(str(result[0]).strip(), str(otp).strip()):
        return True
    return False


def reset_password(email, new_password):
    conn = get_connection()
    cursor = conn.cursor()
    hashed_pwd = hash_password(new_password)
    cursor.execute(
        "UPDATE users SET password = %s WHERE email = %s",
        (hashed_pwd, email)
    )
    conn.commit()
    rows = cursor.rowcount
    cursor.close()
    conn.close()
    return rows > 0


def email_exists(email):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM users WHERE email = %s", (email,))
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    return result is not None


# ==============================================================================
# Checklist Persistence
# ==============================================================================

def save_checklist(user_id, category, items):
    """items: list of {"text": str, "checked": bool}"""
    conn = get_connection()
    cursor = conn.cursor()
    items_json = json.dumps(items)
    cursor.execute(
        "SELECT id FROM checklists WHERE user_id = %s AND category = %s",
        (user_id, category)
    )
    existing = cursor.fetchone()
    if existing:
        cursor.execute(
            "UPDATE checklists SET items = %s, updated_at = NOW() WHERE id = %s",
            (items_json, existing[0])
        )
    else:
        cursor.execute(
            "INSERT INTO checklists (user_id, category, items) VALUES (%s, %s, %s)",
            (user_id, category, items_json)
        )
    conn.commit()
    cursor.close()
    conn.close()


def get_checklist(user_id, category):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT items, updated_at FROM checklists WHERE user_id = %s AND category = %s",
        (user_id, category)
    )
    result = cursor.fetchone()
    cursor.close()
    conn.close()
    if result:
        return json.loads(result[0]), result[1]
    return None, None


def delete_checklist(user_id, category):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM checklists WHERE user_id = %s AND category = %s",
        (user_id, category)
    )
    conn.commit()
    rows = cursor.rowcount
    cursor.close()
    conn.close()
    return rows > 0


# ==============================================================================
# Security & Regulatory Audit Logging (CERT-In / Indian IT Act Compliance)
# ==============================================================================

def save_audit_log(user_id, ip_address, user_agent, method, endpoint, action, status_code, execution_time_ms=0.0):
    """
    Persist an audit trail record compliant with CERT-In & Indian IT Act intermediary guidelines.
    Logs IP address, user identity, action, endpoint, status, and request duration.
    """
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO user_audit_logs 
               (user_id, ip_address, user_agent, method, endpoint, action, status_code, execution_time_ms) 
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (user_id, str(ip_address)[:45], str(user_agent)[:500], str(method)[:10],
             str(endpoint)[:255], str(action)[:100], int(status_code), float(execution_time_ms))
        )
        conn.commit()
        cursor.close()
        conn.close()
    except Exception:
        pass


def get_audit_logs(limit=100):
    """
    Retrieve recent audit logs for administrative inspection and compliance review.
    """
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT a.id, a.user_id, u.name, u.email, a.ip_address, a.method, 
                      a.endpoint, a.action, a.status_code, a.execution_time_ms, a.created_at
               FROM user_audit_logs a
               LEFT JOIN users u ON a.user_id = u.id
               ORDER BY a.created_at DESC
               LIMIT %s""",
            (int(limit),)
        )
        logs = cursor.fetchall()
        cursor.close()
        conn.close()
        return logs
    except Exception:
        return []
