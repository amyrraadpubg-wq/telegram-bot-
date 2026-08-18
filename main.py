#!/usr/bin/env python3

from __future__ import annotations

import json
import logging
import os
import re
import signal
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


LOGGER = logging.getLogger("anonymous-telegram-bot")

TELEGRAM_MAX_TEXT = 4096

REFERENCE_PATTERN = re.compile(
    r"^/reply\s+(Q\d+)\s+([\s\S]+)$",
    re.IGNORECASE,
)


class TelegramApiError(RuntimeError):
    """خطأ صادر من Telegram API."""


class TelegramApi:
    def __init__(self, token: str) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"

    def call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 35,
    ) -> Any:
        body = json.dumps(
            payload or {},
            ensure_ascii=False,
        ).encode("utf-8")

        request = Request(
            f"{self.base_url}/{method}",
            data=body,
            headers={
                "Content-Type": "application/json",
            },
            method="POST",
        )

        try:
            with urlopen(request, timeout=timeout) as response:
                result = json.loads(
                    response.read().decode("utf-8")
                )

        except (
            HTTPError,
            URLError,
            TimeoutError,
            json.JSONDecodeError,
        ) as exc:
            raise TelegramApiError(
                f"Telegram request failed: {exc}"
            ) from exc

        if not result.get("ok"):
            description = result.get(
                "description",
                "Unknown Telegram API error",
            )
            raise TelegramApiError(description)

        return result.get("result")

    def get_updates(
        self,
        offset: int | None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": 30,
            "allowed_updates": ["message"],
        }

        if offset is not None:
            payload["offset"] = offset

        return self.call(
            "getUpdates",
            payload,
            timeout=40,
        )

    def send_message(
        self,
        chat_id: int,
        text: str,
    ) -> dict[str, Any]:
        payload = {
            "chat_id": chat_id,
            "text": text,
        }

        return self.call(
            "sendMessage",
            payload,
        )


class MessageStore:
    def __init__(self, database_path: str) -> None:
        path = Path(database_path)

        path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        self.connection = sqlite3.connect(path)

        self.connection.row_factory = sqlite3.Row

        self.connection.execute(
            "PRAGMA journal_mode=WAL"
        )

        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS inbox_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reference TEXT NOT NULL UNIQUE,
                admin_message_id INTEGER NOT NULL UNIQUE,
                user_chat_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                answered_at TEXT
            );

            CREATE TABLE IF NOT EXISTS processed_updates (
                update_id INTEGER PRIMARY KEY,
                processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

        self.connection.commit()

    def next_reference(self) -> str:
        row = self.connection.execute(
            """
            SELECT COALESCE(MAX(id), 0) + 1 AS next_id
            FROM inbox_messages
            """
        ).fetchone()

        return f"Q{int(row['next_id']):06d}"

    def add_message(
        self,
        reference: str,
        admin_message_id: int,
        user_chat_id: int,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO inbox_messages (
                reference,
                admin_message_id,
                user_chat_id
            )
            VALUES (?, ?, ?)
            """,
            (
                reference,
                admin_message_id,
                user_chat_id,
            ),
        )

        self.connection.commit()

    def find_by_admin_message(
        self,
        admin_message_id: int,
    ) -> sqlite3.Row | None:
        return self.connection.execute(
            """
            SELECT reference, user_chat_id, answered_at
            FROM inbox_messages
            WHERE admin_message_id = ?
            """,
            (admin_message_id,),
        ).fetchone()

    def find_by_reference(
        self,
        reference: str,
    ) -> sqlite3.Row | None:
        return self.connection.execute(
            """
            SELECT reference, user_chat_id, answered_at
            FROM inbox_messages
            WHERE reference = ?
            """,
            (reference.upper(),),
        ).fetchone()

    def mark_answered(
        self,
        reference: str,
    ) -> None:
        self.connection.execute(
            """
            UPDATE inbox_messages
            SET answered_at = CURRENT_TIMESTAMP
            WHERE reference = ?
            """,
            (reference.upper(),),
        )

        self.connection.commit()

    def has_processed_update(
        self,
        update_id: int,
    ) -> bool:
        row = self.connection.execute(
            """
            SELECT 1
            FROM processed_updates
            WHERE update_id = ?
            """,
            (update_id,),
        ).fetchone()

        return row is not None

    def mark_update_processed(
        self,
        update_id: int,
    ) -> None:
        self.connection.execute(
            """
            INSERT OR IGNORE INTO processed_updates (update_id)
            VALUES (?)
            """,
            (update_id,),
        )

        self.connection.commit()

    def close(self) -> None:
        self.connection.close()


def require_config() -> tuple[str, int, str]:
    token = os.environ.get(
        "TELEGRAM_BOT_TOKEN",
        "",
    ).strip()

    admin_chat_id = os.environ.get(
        "TELEGRAM_ADMIN_CHAT_ID",
        "",
    ).strip()

    database_path = os.environ.get(
        "TELEGRAM_DB_PATH",
        "telegram-bot/data/messages.sqlite3",
    )

    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is required."
        )

    if not admin_chat_id:
        raise RuntimeError(
            "TELEGRAM_ADMIN_CHAT_ID is required."
        )

    try:
        parsed_admin_chat_id = int(
            admin_chat_id
        )
    except ValueError as exc:
        raise RuntimeError(
            "TELEGRAM_ADMIN_CHAT_ID must be a number."
        ) from exc

    return (
        token,
        parsed_admin_chat_id,
        database_path,
    )


def trim_for_telegram(
    text: str,
    limit: int = TELEGRAM_MAX_TEXT,
) -> str:
    if len(text) <= limit:
        return text

    return (
        f"{text[:limit - 80]}\n\n"
        "[تم اختصار الرسالة لأنها طويلة جدًا]"
    )


def user_welcome() -> str:
    return (
        "مرحبًا.\n\n"
        "أرسل رسالتك هنا، وستصل إلى المسؤول "
        "دون إظهار اسمك أو معرفك له. "
        "عندما يجيب، سيصلك الرد من هذا البوت.\n\n"
        "استخدم /help للمساعدة."
    )


def user_help() -> str:
    return (
        "أرسل رسالة نصية مباشرة إلى هذه المحادثة. "
        "لن يظهر للمسؤول اسمك أو معرفك.\n\n"
        "لإلغاء رسالة قبل إرسالها، "
        "استخدم /cancel."
    )


def unsupported_message() -> str:
    return (
        "حاليًا يستقبل البوت الرسائل النصية فقط. "
        "أرسل سؤالك كنص من فضلك."
    )


def admin_inbox_message(
    reference: str,
    text: str,
) -> str:
    return (
        f"رسالة مجهولة {reference}\n"
        "━━━━━━━━━━━━━━\n"
        f"{trim_for_telegram(text, 3700)}\n"
        "━━━━━━━━━━━━━━\n"
        "للرد، اضغط Reply على هذه الرسالة "
        "واكتب إجابتك."
    )


class AnonymousInboxBot:
    def __init__(
        self,
        api: TelegramApi,
        store: MessageStore,
        admin_chat_id: int,
    ) -> None:
        self.api = api
        self.store = store
        self.admin_chat_id = admin_chat_id
        self.running = True

    def stop(
        self,
        *_args: Any,
    ) -> None:
        self.running = False

    def handle_update(
        self,
        update: dict[str, Any],
    ) -> None:
        message = update.get("message")

        if not isinstance(message, dict):
            return

        chat = message.get("chat") or {}
        chat_id = chat.get("id")

        if not isinstance(chat_id, int):
            return

        text = message.get("text")

        if isinstance(text, str) and text.startswith("/"):
            command = (
                text.split(maxsplit=1)[0]
                .split("@", maxsplit=1)[0]
                .lower()
            )

            if chat_id == self.admin_chat_id:
                self.handle_admin_command(
                    message,
                    command,
                    text,
                )
            else:
                self.handle_user_command(
                    chat_id,
                    command,
                )

            return

        if chat_id == self.admin_chat_id:
            self.handle_admin_reply(message)
        else:
            self.handle_user_message(
                chat_id,
                text,
            )

    def handle_user_command(
        self,
        chat_id: int,
        command: str,
    ) -> None:
        if command in {"/start", "/help"}:
            if command == "/start":
                message = user_welcome()
            else:
                message = user_help()

            self.api.send_message(
                chat_id,
                message,
            )

        elif command == "/cancel":
            self.api.send_message(
                chat_id,
                "لا توجد رسالة قيد الإرسال.",
            )

        else:
            self.api.send_message(
                chat_id,
                "الأمر غير معروف. استخدم /help.",
            )

    def handle_user_message(
        self,
        chat_id: int,
        text: Any,
    ) -> None:
        if (
            not isinstance(text, str)
            or not text.strip()
        ):
            self.api.send_message(
                chat_id,
                unsupported_message(),
            )
            return

        reference = self.store.next_reference()

        admin_message = self.api.send_message(
            self.admin_chat_id,
            admin_inbox_message(
                reference,
                text.strip(),
            ),
        )

        self.store.add_message(
            reference,
            admin_message["message_id"],
            chat_id,
        )

        self.api.send_message(
            chat_id,
            (
                f"تم استلام رسالتك برقم {reference}. "
                "سيصلك الرد هنا عند الإجابة."
            ),
        )

        LOGGER.info(
            "Received anonymous message %s",
            reference,
        )

    def handle_admin_command(
        self,
        message: dict[str, Any],
        command: str,
        text: str,
    ) -> None:
        if command == "/help":
            self.api.send_message(
                self.admin_chat_id,
                (
                    "للرد: اضغط Reply على رسالة مجهولة "
                    "واكتب الرد.\n"
                    "أو استخدم:\n"
                    "/reply Q000001 نص الرد"
                ),
            )
            return

        match = REFERENCE_PATTERN.match(
            text.strip()
        )

        if match:
            self.send_admin_reply(
                match.group(1),
                match.group(2).strip(),
            )
            return

        if command == "/start":
            self.api.send_message(
                self.admin_chat_id,
                (
                    "لوحة الرسائل جاهزة. "
                    "ستصل الرسائل المجهولة هنا، "
                    "ويمكنك الرد عليها باستخدام Reply."
                ),
            )
            return

        self.api.send_message(
            self.admin_chat_id,
            (
                "استخدم Reply على رسالة مجهولة "
                "لإرسال الإجابة، أو /help "
                "لعرض التعليمات."
            ),
        )

    def handle_admin_reply(
        self,
        message: dict[str, Any],
    ) -> None:
        reply_to = (
            message.get("reply_to_message")
            or {}
        )

        admin_message_id = reply_to.get(
            "message_id"
        )

        text = message.get("text")

        if (
            not isinstance(admin_message_id, int)
            or not isinstance(text, str)
        ):
            self.api.send_message(
                self.admin_chat_id,
                (
                    "استخدم Reply على رسالة مجهولة، "
                    "واكتب إجابة نصية."
                ),
            )
            return

        saved_message = (
            self.store.find_by_admin_message(
                admin_message_id
            )
        )

        if saved_message is None:
            self.api.send_message(
                self.admin_chat_id,
                (
                    "لم أجد رسالة مرتبطة بهذا الرد. "
                    "استخدم /help."
                ),
            )
            return

        self.send_admin_reply(
            saved_message["reference"],
            text.strip(),
        )

    def send_admin_reply(
        self,
        reference: str,
        text: str,
    ) -> None:
        if not text:
            self.api.send_message(
                self.admin_chat_id,
                "لا يمكن إرسال رد فارغ.",
            )
            return

        saved_message = (
            self.store.find_by_reference(
                reference
            )
        )

        if saved_message is None:
            self.api.send_message(
                self.admin_chat_id,
                f"لا توجد رسالة بالرقم {reference}.",
            )
            return

        if saved_message["answered_at"] is not None:
            self.api.send_message(
                self.admin_chat_id,
                (
                    f"تمت الإجابة على {reference} مسبقًا. "
                    "يمكنك إرسال رد جديد إذا رغبت."
                ),
            )

        self.api.send_message(
            int(saved_message["user_chat_id"]),
            (
                f"رد على رسالتك {reference}:\n\n"
                f"{trim_for_telegram(text)}"
            ),
        )

        self.store.mark_answered(reference)

        self.api.send_message(
            self.admin_chat_id,
            f"تم إرسال الرد إلى {reference}.",
        )

        LOGGER.info(
            "Answered anonymous message %s",
            reference,
        )

    def run(self) -> None:
        offset: int | None = None

        LOGGER.info(
            "Anonymous Telegram inbox bot is running"
        )

        while self.running:
            try:
                updates = self.api.get_updates(
                    offset
                )

                for update in updates:
                    update_id = update.get(
                        "update_id"
                    )

                    if not isinstance(update_id, int):
                        continue

                    offset = update_id + 1

                    if self.store.has_processed_update(
                        update_id
                    ):
                        continue

                    self.handle_update(update)

                    self.store.mark_update_processed(
                        update_id
                    )

            except TelegramApiError as exc:
                LOGGER.error(
                    "Telegram error: %s",
                    exc,
                )
                time.sleep(5)

            except Exception:
                LOGGER.exception(
                    "Unexpected bot error"
                )
                time.sleep(3)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get(
            "LOG_LEVEL",
            "INFO",
        ).upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    token, admin_chat_id, database_path = (
        require_config()
    )

    store = MessageStore(database_path)

    bot = AnonymousInboxBot(
        TelegramApi(token),
        store,
        admin_chat_id,
    )

    signal.signal(
        signal.SIGINT,
        bot.stop,
    )

    signal.signal(
        signal.SIGTERM,
        bot.stop,
    )

    try:
        bot.run()
    finally:
        store.close()
        LOGGER.info("Bot stopped")


if __name__ == "__main__":
    main()
