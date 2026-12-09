import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

@dataclass(frozen=True)
class Settings:
    bitrix_webhook: str = os.getenv("BITRIX_WEBHOOK","").strip()
    timezone: str = os.getenv("TIMEZONE","Europe/Minsk").strip()
    refresh_seconds: int = int(os.getenv("REFRESH_SECONDS","60"))
    event_token: str = os.getenv("BITRIX_EVENT_TOKEN","").strip()
    admin_key: str = os.getenv("ADMIN_KEY","").strip()
    view_password: str = os.getenv("VIEW_PASSWORD","").strip()
    marketer_password: str = os.getenv("MARKETER_PASSWORD", "").strip()
    dashboard_session_secret: str = os.getenv("DASHBOARD_SESSION_SECRET", "").strip()
    dashboard_public_url: str = os.getenv(
        "DASHBOARD_PUBLIC_URL", "https://mavis-operational-dashboard.onrender.com"
    ).strip().rstrip("/")
    # Local Bitrix24 application. These values are intentionally server-only:
    # the browser sends a short-lived launch token, never a dashboard secret.
    bitrix_portal_domain: str = os.getenv("BITRIX_PORTAL_DOMAIN", "").strip().lower()
    bitrix_local_application_token: str = os.getenv("BITRIX_LOCAL_APPLICATION_TOKEN", "").strip()
    bitrix_local_session_secret: str = os.getenv("BITRIX_LOCAL_SESSION_SECRET", "").strip()
    bitrix_local_session_seconds: int = int(os.getenv("BITRIX_LOCAL_SESSION_SECONDS", "28800"))
    bitrix_director_user_ids: str = os.getenv("BITRIX_DIRECTOR_USER_IDS", "").strip()
    data_dir: Path = Path(os.getenv("DATA_DIR","./data")).expanduser()
    demo_mode: bool = os.getenv("DEMO_MODE","false").lower() in {"1","true","yes","y"}
    supabase_url: str = os.getenv("SUPABASE_URL","").strip()
    supabase_key: str = os.getenv("SUPABASE_KEY", os.getenv("SUPABASE_SERVICE_ROLE_KEY","")).strip()
    clean_revenue_url: str = os.getenv("CLEAN_REVENUE_URL", "").strip()
    clean_revenue_token: str = os.getenv("CLEAN_REVENUE_TOKEN", "").strip()
    jarvis_operations_url: str = os.getenv("JARVIS_OPERATIONS_URL", "").strip()
    jarvis_operations_token: str = os.getenv("JARVIS_OPERATIONS_TOKEN", "").strip()
    aiai_api_key: str = os.getenv("AIAI_API_KEY", "").strip()
    aiai_base_url: str = os.getenv("AIAI_BASE_URL", "https://api.aiai.by/v1").strip().rstrip("/")
    aiai_context_model: str = os.getenv("AIAI_CONTEXT_MODEL", "gpt-4o-mini").strip()
    assistant_chat_url: str = os.getenv("ASSISTANT_CHAT_URL", "https://mavis-bitrix-expert-assistant.onrender.com").strip()
    dashboard_chat_token: str = os.getenv("DASHBOARD_CHAT_TOKEN", "").strip()
    # Sender is kept server-side.  A blank value intentionally makes the
    # acts campaign preview-only instead of sending from an unverified mailbox.
    acts_scan_email_from: str = os.getenv("ACTS_SCAN_EMAIL_FROM", "").strip()
    # The expert assistant has the Bitrix IM permission required to read files
    # posted into the new task-chat UI.  The dashboard calls only its small,
    # authenticated file resolver; it never exposes either credential.
    acts_task_files_bridge_url: str = os.getenv("ACTS_TASK_FILES_BRIDGE_URL", "").strip().rstrip("/")
    acts_task_files_bridge_token: str = os.getenv("ACTS_TASK_FILES_BRIDGE_TOKEN", "").strip()
    bitrix_bi_login: str = os.getenv("BITRIX_BI_LOGIN", "").strip()
    bitrix_bi_password: str = os.getenv("BITRIX_BI_PASSWORD", "").strip()
    bitrix_bi_report_url: str = os.getenv(
        "BITRIX_BI_REPORT_URL",
        "https://mavisgroup.bitrix24.by/bi/dashboard/detail/80/",
    ).strip()
    telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_reports_paused: bool = os.getenv("TELEGRAM_REPORTS_PAUSED", "false").lower() in {"1", "true", "yes", "y"}

settings=Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
