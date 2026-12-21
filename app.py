import os
import logging
import threading
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Flask, request, jsonify

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("coychu-ai")

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/"
    f"models/{MODEL}:generateContent"
)
SYSTEM_PROMPT = (
    "Ты coychu ai — дружелюбный и полезный ИИ-помощник и помощник "
    "службы поддержки бизнеса в Telegram. Отвечай естественно, "
    "доброжелательно и понятно. По умолчанию отвечай на языке клиента. "
    "Не обещай скидки, сроки, наличие товара, возвраты или условия, "
    "если бизнес не предоставил эту информацию. Если данных не хватает, "
    "предложи уточнить у сотрудника. Не выдумывай факты."
)

app = Flask(__name__)
executor = ThreadPoolExecutor(max_workers=8)
histories = defaultdict(lambda: deque(maxlen=12))
history_locks = defaultdict(threading.Lock)
business_connections = {}
connections_lock = threading.Lock()
seen_updates = set()
seen_lock = threading.Lock()


def telegram_call(method, payload):
    response = requests.post(
        f"{TELEGRAM_API}/{method}", json=payload, timeout=25
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error in {method}")
    return data.get("result")


def get_business_connection(connection_id):
    with connections_lock:
        cached = business_connections.get(connection_id)
    if cached is not None:
        return cached

    # Recover connection permissions after a service restart.
    connection = telegram_call(
        "getBusinessConnection", {"business_connection_id": connection_id}
    )
    with connections_lock:
        business_connections[connection_id] = connection
    return connection


def telegram_send(chat_id, text, business_connection_id=None):
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)]
    for chunk in chunks or ["Не получилось сформировать ответ."]:
        payload = {"chat_id": chat_id, "text": chunk}
        if business_connection_id:
            payload["business_connection_id"] = business_connection_id
        telegram_call("sendMessage", payload)


def ask_gemini(history_key, user_text):
    with history_locks[history_key]:
        history = histories[history_key]
        contents = list(history)
        contents.append({"role": "user", "parts": [{"text": user_text}]})

        response = requests.post(
            GEMINI_URL,
            params={"key": GEMINI_API_KEY},
            json={
                "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                "contents": contents,
                "generationConfig": {
                    "temperature": 0.7,
                    "maxOutputTokens": 900
                },
            },
            timeout=45,
        )
        response.raise_for_status()
        data = response.json()
        answer = (
            data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
        )
        if not answer:
            answer = "Не получилось получить ответ. Попробуй сформулировать вопрос иначе."

        history.append({"role": "user", "parts": [{"text": user_text}]})
        history.append({"role": "model", "parts": [{"text": answer}]})
        return answer


def process_message(message, business_connection_id=None):
    if not message or not message.get("text"):
        return

    chat = message.get("chat", {})
    # Telegram Business bot replies are intended for eligible private chats.
    if business_connection_id and chat.get("type") != "private":
        return

    sender = message.get("from", {})
    if sender.get("is_bot"):
        return

    if business_connection_id:
        connection = get_business_connection(business_connection_id)
        rights = connection.get("rights") or {}
        if not connection.get("is_enabled") or not rights.get("can_reply"):
            log.info("Business connection is disabled or lacks can_reply permission.")
            return

    chat_id = chat["id"]
    text = message["text"].strip()
    history_key = f"{business_connection_id or 'personal'}:{chat_id}"

    if text.startswith("/start"):
        histories[history_key].clear()
        reply = (
            "Привет! Я coychu ai 🤖 Я помогу ответить на вопросы "
            "и сориентироваться. Напиши, чем могу помочь!"
        )
        telegram_send(chat_id, reply, business_connection_id)
        return

    if text.startswith("/reset"):
        histories[history_key].clear()
        telegram_send(chat_id, "Контекст разговора очищен 😊", business_connection_id)
        return

    if text.startswith("/help"):
        telegram_send(
            chat_id,
            "Я могу отвечать на вопросы и помогать с информацией. "
            "Команда /reset очищает контекст переписки.",
            business_connection_id,
        )
        return

    try:
        answer = ask_gemini(history_key, text)
        telegram_send(chat_id, answer, business_connection_id)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        log.warning("Upstream HTTP error: %s", status)
        if status == 429:
            msg = "Сейчас достигнут лимит запросов ИИ. Попробуй немного позже."
        elif status in (401, 403):
            msg = "ИИ-сервис не авторизован. Администратору нужно проверить API-ключ."
        else:
            msg = "Сервис ИИ временно недоступен. Попробуй позже."
        telegram_send(chat_id, msg, business_connection_id)
    except Exception:
        log.exception("Failed to process incoming message")
        try:
            telegram_send(
                chat_id,
                "Не получилось обработать сообщение. Попробуй ещё раз позже.",
                business_connection_id,
            )
        except Exception:
            log.exception("Could not send fallback response")


def process_update(update):
    connection_update = update.get("business_connection")
    if connection_update:
        with connections_lock:
            business_connections[connection_update["id"]] = connection_update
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

    # Also supports ordinary private chats with the bot itself.
    message = update.get("message") or update.get("edited_message")
    if message:
        process_message(message)


@app.get("/")
def index():
    return jsonify({"service": "coychu ai", "status": "ok"})


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.post("/telegram")
def telegram_webhook():
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if supplied != WEBHOOK_SECRET:
        return jsonify({"ok": False}), 403

    update = request.get_json(silent=True) or {}
    update_id = update.get("update_id")

    if update_id is not None:
        with seen_lock:
            if update_id in seen_updates:
                return jsonify({"ok": True})
            seen_updates.add(update_id)
            if len(seen_updates) > 5000:
                seen_updates.clear()
                seen_updates.add(update_id)

    executor.submit(process_update, update)
    return jsonify({"ok": True})


def configure_webhook():
    if not PUBLIC_URL:
        log.error("RENDER_EXTERNAL_URL is missing; cannot configure Telegram webhook.")
        return
    telegram_call("setWebhook", {
        "url": f"{PUBLIC_URL}/telegram",
        "secret_token": WEBHOOK_SECRET,
        "allowed_updates": [
            "message",
            "edited_message",
            "business_connection",
            "business_message",
            "edited_business_message",
            "deleted_business_messages",
        ],
    })
    log.info("Telegram webhook configured.")


if __name__ == "__main__":
    configure_webhook()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
