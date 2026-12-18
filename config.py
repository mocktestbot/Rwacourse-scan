import os

# ================= CORE CREDENTIALS =================
API_ID = int(os.getenv("API_ID", "12345678"))
API_HASH = os.getenv("API_HASH", "your_api_hash_here")
BOT_TOKEN = os.getenv("BOT_TOKEN", "your_bot_token_here")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip()]

# Primary + Secondary Overflow MongoDB Atlas (512MB Space Saver)
MONGO_URI = os.getenv("MONGO_URI", "mongodb+srv://user:pass@cluster.mongodb.net/?retryWrites=true&w=majority")
MONGO_OVERFLOW_URI = os.getenv("MONGO_OVERFLOW_URI", "").strip()
DB_NAME = os.getenv("DB_NAME", "rwa_hybrid_pro_v4")
OVERFLOW_THRESHOLD_MB = float(os.getenv("OVERFLOW_THRESHOLD_MB", "420"))

# Legacy DBs to unify seamlessly (Zero Re-Scan for Old DB courses)
LEGACY_DB_NAMES = [
    x.strip()
    for x in os.getenv("LEGACY_DB_NAMES", "rwa_ultra_vault_v2,rwa_ultra_vault,rwa_hybrid_pro_v3").split(",")
    if x.strip()
]

# Web Panel & Render
PORT = int(os.getenv("PORT", "10000"))
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")
ADMIN_PIN = os.getenv("ADMIN_PIN", "123456")

# v5 Turbo Speed Profiles (Concurrency + Request Delay)
SPEED_PROFILES = {
    "turbo": {"concurrency": 10, "delay_min": 0.05, "delay_max": 0.15, "flush_every": 15},
    "fast":  {"concurrency": 5,  "delay_min": 0.25, "delay_max": 0.50, "flush_every": 10},
    "safe":  {"concurrency": 2,  "delay_min": 0.90, "delay_max": 1.60, "flush_every": 6},
}

RETRY_BACKOFF = [2, 6, 14]
NET_SLEEP_CHECK_SEC = 15
CIRCUIT_BREAKER_THRESHOLD = 6
CIRCUIT_BREAKER_COOLDOWN_SEC = 180
PROXY_COOLDOWN_SEC = 120
STUCK_JOB_TIMEOUT_SEC = 180
DEFAULT_LOCKED_ERROR_STREAK = 10
RECYCLE_BIN_DAYS = 7

EXPORT_TMP_DIR = os.path.abspath("tmp_exports")
os.makedirs(EXPORT_TMP_DIR, exist_ok=True)

DEFAULT_CAPTION = (
    "**Batch Name:** {batch_name}\n"
    "**Subject:** {subject_name}\n"
    "**Topic:** {chapter_name}\n"
    "**Class Number:** {class_no}\n"
    "**Title:** {title}\n"
    "**Size:** {size}\n"
    "**Pages/Duration:** {extra_meta}\n"
    "**Type:** {file_type}"
)
