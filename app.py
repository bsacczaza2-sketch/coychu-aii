import os
import logging
import threading
import hmac
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import requests
from flask import Flask, request, jsonify

# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s"
)
log = logging.getLogger("coychu-ai")

# ============================================================
# ENVIRONMENT VARIABLES
# ============================================================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")

# Можно изменить модель в Render -> Environment.
# Это Workers AI model ID, а не название модели Gemini.
CLOUDFLARE_MODEL = os.getenv(
    "CLOUDFLARE_MODEL",
    "@cf/meta/llama-3.1-8b-instruct"
)

PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

required_env = {
    "TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN,
    "CLOUDFLARE_ACCOUNT_ID": CLOUDFLARE_ACCOUNT_ID,
    "CLOUDFLARE_API_TOKEN": CLOUDFLARE_API_TOKEN,
    "WEBHOOK_SECRET": WEBHOOK_SECRET,
}

missing = [name for name, value in required_env.items() if not value]
if missing:
    raise RuntimeError(
        "Missing required environment variables: " + ", ".join(missing)
    )

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

# Cloudflare Workers AI REST API
encoded_model = quote(CLOUDFLARE_MODEL, safe="@/")
CLOUDFLARE_URL = (
    "https://api.cloudflare.com/client/v4/accounts/"
    f"{CLOUDFLARE_ACCOUNT_ID}/ai/run/{encoded_model}"
)

# ============================================================
# AI SYSTEM PROMPT
# ============================================================

SYSTEM_PROMPT = (
    "Ты coychu ai — дружелюбный и полезный ИИ-помощник "
    "и помощник службы поддержки бизнеса в Telegram. "
    "Отвечай естественно, доброжелательно и понятно. "
    "По умолчанию отвечай на языке клиента. "
    "Не обещай скидки, сроки, наличие товара, возвраты "
    "или условия, если бизнес не предоставил эту информацию. "
    "Если данных не хватает, предложи уточнить у сотрудника. "
    "Не выдумывай факты."
)

# ============================================================
# APPLICATION / STATE
# ============================================================

app = Flask(__name__)
executor = ThreadPoolExecutor(max_workers=8)

# Храним до 12 сообщений (6 пар user/model) на диалог.
histories = defaultdict(lambda: deque(maxlen=12))
history_locks = defaultdict(threading.Lock)

business_connections = {}
connections_lock = threading.Lock()

# Защита от повторной обработки update_id.
# Ограниченный кэш вместо очистки всего набора разом.
SEEN_UPDATES_LIMIT = 10000
seen_updates = set()
seen_updates_order = deque(maxlen=SEEN_UPDATES_LIMIT)
seen_lock = threading.Lock()


def mark_update_seen(update_id):
    """Возвращает True, если update_id уже обрабатывался."""
    if update_id is None:
        return False

    with seen_lock:
        if update_id in seen_updates:
            return True

        if len(seen_updates_order) == SEEN_UPDATES_LIMIT:
            oldest = seen_updates_order.popleft()
            seen_updates.discard(oldest)

        seen_updates_order.append(update_id)
        seen_updates.add(update_id)
        return False


# ============================================================
# TELEGRAM API
# ============================================================

def telegram_call(method, payload):
    response = requests.post(
        f"{TELEGRAM_API}/{method}",
        json=payload,
        timeout=25
    )
    response.raise_for_status()

    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {method}: {data}")

    return data.get("result")


def get_business_connection(connection_id):
    with connections_lock:
        cached = business_connections.get(connection_id)

    if cached is not None:
        return cached

    connection = telegram_call(
        "getBusinessConnection",
        {"business_connection_id": connection_id}
    )

    with connections_lock:
        business_connections[connection_id] = connection

    return connection


def telegram_send(chat_id, text, business_connection_id=None):
    text = str(text or "").strip()
    if not text:
        text = "Не получилось сформировать ответ."

    # Telegram ограничивает длину текстового сообщения.
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)]

    for chunk in chunks:
        payload = {
            "chat_id": chat_id,
            "text": chunk
        }

        if business_connection_id:
            payload["business_connection_id"] = business_connection_id

        telegram_call("sendMessage", payload)


# ============================================================
# CLOUDFLARE WORKERS AI
# ============================================================

def ask_cloudflare(history_key, user_text):
    """
    Отправляет историю диалога в Cloudflare Workers AI.
    Workers AI chat-модели принимают список messages
    и возвращают текст в result.response.
    """
    with history_locks[history_key]:
        history = list(histories[history_key])

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ]

        for item in history:
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and content:
                messages.append({
                    "role": role,
                    "content": content
                })

        messages.append({
            "role": "user",
            "content": user_text
        })

        payload = {
            "messages": messages,
            "temperature": 0.7,
            "max_tokens": 900
        }

        response = requests.post(
            CLOUDFLARE_URL,
            headers={
                "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
                "Content-Type": "application/json"
            },
            json=payload,
            timeout=60
        )

        if not response.ok:
            # Не выводим API-токен или заголовки авторизации в логи.
            log.error(
                "Cloudflare Workers AI HTTP %s: %s",
                response.status_code,
                response.text[:3000]
            )

        response.raise_for_status()

        data = response.json()

        if not data.get("success", True):
            errors = data.get("errors", [])
            raise RuntimeError(
                f"Cloudflare Workers AI returned success=false: {errors}"
            )

        result = data.get("result") or {}
        answer = result.get("response", "")

        # Некоторые модели/ответы могут возвращать другой формат.
        if not isinstance(answer, str) or not answer.strip():
            log.error(
                "Unexpected Cloudflare response format: %s",
                str(data)[:2000]
            )
            raise RuntimeError(
                "Cloudflare Workers AI returned an empty or unexpected response"
            )

        answer = answer.strip()

        # Сохраняем историю только после успешного ответа модели.
        histories[history_key].append({
            "role": "user",
            "content": user_text
        })
        histories[history_key].append({
            "role": "assistant",
            "content": answer
        })

        return answer


# ============================================================
# MESSAGE PROCESSING
# ============================================================

def process_message(message, business_connection_id=None):
    if not message or not message.get("text"):
        return

    chat = message.get("chat") or {}

    # Business-сообщения обрабатываем только в личных чатах.
    if business_connection_id and chat.get("type") != "private":
        return

    sender = message.get("from") or {}
    if sender.get("is_bot"):
        return

    if business_connection_id:
        connection = get_business_connection(business_connection_id)
        rights = connection.get("rights") or {}

        if (
            not connection.get("is_enabled")
            or not rights.get("can_reply")
        ):
            log.info(
                "Business connection disabled or missing can_reply permission."
            )
            return

    chat_id = chat.get("id")
    if chat_id is None:
        return

    user_text = message["text"].strip()
    if not user_text:
        return

    history_key = f"{business_connection_id or 'personal'}:{chat_id}"

    # START
    if user_text.startswith("/start"):
        with history_locks[history_key]:
            histories[history_key].clear()

        telegram_send(
            chat_id,
            "Привет! Я coychu ai 🤖 "
            "Я помогу ответить на вопросы и сориентироваться. "
            "Напиши, чем могу помочь!",
            business_connection_id
        )
        return

    # RESET
    if user_text.startswith("/reset"):
        with history_locks[history_key]:
            histories[history_key].clear()

        telegram_send(
            chat_id,
            "Контекст разговора очищен 😊",
            business_connection_id
        )
        return

    # HELP
    if user_text.startswith("/help"):
        telegram_send(
            chat_id,
            "Я могу отвечать на вопросы и помогать с информацией.\n\n"
            "Команда /reset очищает контекст переписки.",
            business_connection_id
        )
        return

    # CLOUDFLARE REQUEST
    try:
        answer = ask_cloudflare(history_key, user_text)

    except requests.HTTPError as exc:
        response = exc.response
        status = response.status_code if response is not None else 0
        body = response.text[:2000] if response is not None else ""

        log.error(
            "Cloudflare request failed: HTTP %s; body=%s",
            status,
            body
        )

        if status in (401, 403):
            reply = (
                "Cloudflare не авторизовал запрос. "
                "Администратору нужно проверить API-токен "
                "и его разрешения Workers AI."
            )
        elif status == 400:
            reply = (
                "Cloudflare отклонил запрос. "
                "Администратору нужно проверить модель "
                "и формат запроса Workers AI."
            )
        elif status == 429:
            reply = (
                "Сейчас достигнут лимит запросов ИИ. "
                "Попробуй немного позже."
            )
        else:
            reply = (
                "Сервис ИИ временно недоступен. "
                "Попробуй позже."
            )

        try:
            telegram_send(chat_id, reply, business_connection_id)
        except Exception:
            log.exception("Could not send Cloudflare error message")
        return

    except requests.RequestException:
        log.exception("Cloudflare network error")
        answer = (
            "Не удалось связаться с ИИ. "
            "Попробуй немного позже."
        )

    except Exception:
        log.exception("Unexpected Workers AI error")
        answer = (
            "Произошла ошибка при обработке сообщения. "
            "Попробуй позже."
        )

    # SEND RESPONSE
    try:
        telegram_send(chat_id, answer, business_connection_id)
    except Exception:
        log.exception("Failed to send Telegram response")


# ============================================================
# UPDATE PROCESSING
# ============================================================

def process_update(update):
    connection_update = update.get("business_connection")

    if connection_update:
        connection_id = connection_update.get("id")
        if connection_id:
            with connections_lock:
                business_connections[connection_id] = connection_update
        return

    business_message = (
        update.get("business_message")
        or update.get("edited_business_message")
    )

    if business_message:
        connection_id = business_message.get("business_connection_id")
        if connection_id:
            process_message(business_message, connection_id)
        return

    message = (
        update.get("message")
        or update.get("edited_message")
    )

    if message:
        process_message(message)


# ============================================================
# FLASK ROUTES
# ============================================================

@app.get("/")
def index():
    return jsonify({
        "service": "coychu ai",
        "status": "ok",
        "ai_provider": "Cloudflare Workers AI",
        "model": CLOUDFLARE_MODEL
    })


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.post("/telegram")
def telegram_webhook():
    supplied = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token",
        ""
    )

    if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
        return jsonify({"ok": False}), 403

    update = request.get_json(silent=True) or {}

    update_id = update.get("update_id")
    if mark_update_seen(update_id):
        return jsonify({"ok": True})

    # Telegram получает быстрый HTTP 200, обработка идёт в фоне.
    try:
        executor.submit(process_update, update)
    except RuntimeError:
        log.exception("Could not submit Telegram update to executor")
        return jsonify({"ok": False}), 503

    return jsonify({"ok": True})


# ============================================================
# WEBHOOK CONFIGURATION
# ============================================================

def configure_webhook():
    if not PUBLIC_URL:
        log.error(
            "RENDER_EXTERNAL_URL is missing. "
            "Cannot configure Telegram webhook."
        )
        return

    telegram_call(
        "setWebhook",
        {
            "url": f"{PUBLIC_URL}/telegram",
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": [
                "message",
                "edited_message",
                "business_connection",
                "business_message",
                "edited_business_message",
                "deleted_business_messages"
            ]
        }
    )

    log.info("Telegram webhook configured successfully.")


# ============================================================
# START SERVER
# ============================================================

if __name__ == "__main__":
    try:
        configure_webhook()
    except Exception:
        log.exception("Could not configure Telegram webhook")

    port = int(os.getenv("PORT", "10000"))

    log.info(
        "Starting coychu ai on port %s; provider=Cloudflare Workers AI; model=%s",
        port,
        CLOUDFLARE_MODEL
    )

    app.run(
        host="0.0.0.0",
        port=port,
        threaded=True
    )
