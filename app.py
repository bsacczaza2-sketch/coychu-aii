import os
import logging
import threading
import hmac
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Flask, request, jsonify

# =========================
# LOGGING
# =========================

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s"
)

log = logging.getLogger("coychu-ai")

# =========================
# ENVIRONMENT VARIABLES
# =========================

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")

MODEL = os.getenv(
    "GEMINI_MODEL",
    "gemini-2.5-flash-lite"
)

PUBLIC_URL = os.getenv(
    "RENDER_EXTERNAL_URL", ""
).rstrip("/")

if not TELEGRAM_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY is missing")

if not WEBHOOK_SECRET:
    raise RuntimeError("WEBHOOK_SECRET is missing")

TELEGRAM_API = (
    f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
)

GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/"
    f"models/{MODEL}:generateContent"
)

# =========================
# AI SYSTEM PROMPT
# =========================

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

# =========================
# APPLICATION
# =========================

app = Flask(__name__)

executor = ThreadPoolExecutor(max_workers=8)

histories = defaultdict(
    lambda: deque(maxlen=12)
)

history_locks = defaultdict(threading.Lock)

business_connections = {}
connections_lock = threading.Lock()

seen_updates = set()
seen_lock = threading.Lock()

# =========================
# TELEGRAM API
# =========================

def telegram_call(method, payload):

    response = requests.post(
        f"{TELEGRAM_API}/{method}",
        json=payload,
        timeout=25
    )

    response.raise_for_status()

    data = response.json()

    if not data.get("ok"):
        raise RuntimeError(
            f"Telegram API error: {method}"
        )

    return data.get("result")


def get_business_connection(connection_id):

    with connections_lock:
        cached = business_connections.get(
            connection_id
        )

    if cached is not None:
        return cached

    connection = telegram_call(
        "getBusinessConnection",
        {
            "business_connection_id": connection_id
        }
    )

    with connections_lock:
        business_connections[connection_id] = connection

    return connection


def telegram_send(
    chat_id,
    text,
    business_connection_id=None
):

    chunks = [
        text[i:i + 4000]
        for i in range(0, len(text), 4000)
    ]

    for chunk in chunks or [
        "Не получилось сформировать ответ."
    ]:

        payload = {
            "chat_id": chat_id,
            "text": chunk
        }

        if business_connection_id:
            payload["business_connection_id"] = (
                business_connection_id
            )

        telegram_call(
            "sendMessage",
            payload
        )

# =========================
# GEMINI API
# =========================

def ask_gemini(history_key, user_text):

    with history_locks[history_key]:

        history = histories[history_key]

        contents = list(history)

        contents.append({
            "role": "user",
            "parts": [
                {"text": user_text}
            ]
        })

        response = requests.post(
            GEMINI_URL,
            params={
                "key": GEMINI_API_KEY
            },
            json={
                "systemInstruction": {
                    "parts": [
                        {"text": SYSTEM_PROMPT}
                    ]
                },
                "contents": contents,
                "generationConfig": {
                    "temperature": 0.7,
                    "maxOutputTokens": 900
                }
            },
            timeout=45
        )

        if not response.ok:
            log.error(
                "Gemini HTTP %s: %s",
                response.status_code,
                response.text[:2000]
            )

        response.raise_for_status()

        data = response.json()

        candidates = data.get("candidates", [])

        if not candidates:
            log.warning(
                "Gemini returned no candidates: %s",
                data.get("promptFeedback", {})
            )

            return (
                "Не получилось сформировать ответ. "
                "Попробуй задать вопрос иначе."
            )

        parts = (
            candidates[0]
            .get("content", {})
            .get("parts", [])
        )

        answer = "\n".join(
            part["text"]
            for part in parts
            if part.get("text")
        ).strip()

        if not answer:
            answer = (
                "Не получилось получить ответ. "
                "Попробуй сформулировать вопрос иначе."
            )

        history.append({
            "role": "user",
            "parts": [
                {"text": user_text}
            ]
        })

        history.append({
            "role": "model",
            "parts": [
                {"text": answer}
            ]
        })

        return answer

# =========================
# MESSAGE PROCESSING
# =========================

def process_message(
    message,
    business_connection_id=None
):

    if not message or not message.get("text"):
        return

    chat = message.get("chat", {})

    if (
        business_connection_id
        and chat.get("type") != "private"
    ):
        return

    sender = message.get("from", {})

    if sender.get("is_bot"):
        return

    if business_connection_id:

        connection = get_business_connection(
            business_connection_id
        )

        rights = connection.get("rights") or {}

        if (
            not connection.get("is_enabled")
            or not rights.get("can_reply")
        ):

            log.info(
                "Business connection disabled "
                "or missing can_reply permission."
            )

            return

    chat_id = chat["id"]

    text = message["text"].strip()

    history_key = (
        f"{business_connection_id or 'personal'}:"
        f"{chat_id}"
    )

    # START

    if text.startswith("/start"):

        with history_locks[history_key]:
            histories[history_key].clear()

        telegram_send(
            chat_id,
            "Привет! Я coychu ai 🤖 "
            "Я помогу ответить на вопросы "
            "и сориентироваться. "
            "Напиши, чем могу помочь!",
            business_connection_id
        )

        return

    # RESET

    if text.startswith("/reset"):

        with history_locks[history_key]:
            histories[history_key].clear()

        telegram_send(
            chat_id,
            "Контекст разговора очищен 😊",
            business_connection_id
        )

        return

    # HELP

    if text.startswith("/help"):

        telegram_send(
            chat_id,
            "Я могу отвечать на вопросы и помогать "
            "с информацией.\n\n"
            "Команда /reset очищает контекст переписки.",
            business_connection_id
        )

        return

    # GEMINI REQUEST

    try:

        answer = ask_gemini(
            history_key,
            text
        )

    except requests.HTTPError as exc:

        response = exc.response

        status = (
            response.status_code
            if response is not None
            else 0
        )

        log.error(
            "Gemini HTTP ERROR: status=%s body=%s",
            status,
            response.text[:3000] if response is not None else "No response"
        )

        if status == 429:

            reply = (
                "Сейчас достигнут лимит запросов ИИ. "
                "Попробуй немного позже."
            )

        elif status in (401, 403):

            reply = (
                "ИИ-сервис не авторизован. "
                "Администратору нужно проверить API-ключ."
            )

        elif status == 400:

            reply = (
                "Ошибка запроса к Gemini. "
                "Администратор проверяет настройки ИИ."
            )

        else:

            reply = (
                "Сервис ИИ временно недоступен. "
                "Попробуй позже."
            )

        try:

            telegram_send(
                chat_id,
                reply,
                business_connection_id
            )

        except Exception:

            log.exception(
                "Could not send Gemini error message"
            )

        return

    except requests.RequestException:

        log.exception(
            "Gemini network error"
        )

        answer = (
            "Не удалось связаться с ИИ. "
            "Попробуй немного позже."
        )

    except Exception:

        log.exception(
            "Unexpected Gemini error"
        )

        answer = (
            "Произошла ошибка при обработке "
            "сообщения. Попробуй позже."
        )

    # SEND RESPONSE

    try:

        telegram_send(
            chat_id,
            answer,
            business_connection_id
        )

    except Exception:

        log.exception(
            "Failed to send Telegram response"
        )

# =========================
# UPDATE PROCESSING
# =========================

def process_update(update):

    connection_update = update.get(
        "business_connection"
    )

    if connection_update:

        with connections_lock:

            business_connections[
                connection_update["id"]
            ] = connection_update

        return

    business_message = (
        update.get("business_message")
        or update.get("edited_business_message")
    )

    if business_message:

        connection_id = business_message.get(
            "business_connection_id"
        )

        if connection_id:

            process_message(
                business_message,
                connection_id
            )

        return

    message = (
        update.get("message")
        or update.get("edited_message")
    )

    if message:

        process_message(message)

# =========================
# FLASK ROUTES
# =========================

@app.get("/")
def index():

    return jsonify({
        "service": "coychu ai",
        "status": "ok"
    })


@app.get("/health")
def health():

    return jsonify({
        "status": "ok"
    })


@app.post("/telegram")
def telegram_webhook():

    supplied = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token",
        ""
    )

    if not hmac.compare_digest(
        supplied,
        WEBHOOK_SECRET
    ):

        return jsonify({
            "ok": False
        }), 403

    update = request.get_json(
        silent=True
    ) or {}

    update_id = update.get("update_id")

    if update_id is not None:

        with seen_lock:

            if update_id in seen_updates:

                return jsonify({
                    "ok": True
                })

            seen_updates.add(update_id)

            if len(seen_updates) > 5000:

                seen_updates.clear()
                seen_updates.add(update_id)

    executor.submit(
        process_update,
        update
    )

    return jsonify({
        "ok": True
    })

# =========================
# WEBHOOK CONFIGURATION
# =========================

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

    log.info(
        "Telegram webhook configured successfully."
    )

# =========================
# START SERVER
# =========================

if __name__ == "__main__":

    try:

        configure_webhook()

    except Exception:

        log.exception(
            "Could not configure Telegram webhook"
        )

    port = int(
        os.getenv("PORT", "10000")
    )

    log.info(
        "Starting coychu ai on port %s",
        port
    )

    app.run(
        host="0.0.0.0",
        port=port
    )
