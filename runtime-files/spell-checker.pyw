import os
import socket
import json
import re
import threading
import time
import sys
from collections import OrderedDict

import requests
import pymorphy3

API_HOST = "127.0.0.1"
API_PORT_SEND = 6411
API_PORT_LISTEN = 6410
TIMEOUT = 5 * 60

SOCKET_READ_CHUNK = 1024 * 1024
MAX_INCOMING_BYTES = 10 * 1024 * 1024
SOCKET_READ_TIMEOUT = 10

YANDEX_SPELLER_URL = "https://speller.yandex.net/services/spellservice.json/checkTexts"
SPELLER_TIMEOUT = 20
SPELLER_LANG = "ru"
SPELLER_FORMAT = "plain"
SPELLER_OPTIONS = 2 + 8

INCLUDE_CAPITALIZATION_ERRORS = True
INCLUDE_REPEAT_WORD_ERRORS = True

IGNORE_WORDS_WITH_DIGITS_LOCAL = False
IGNORE_ALL_CAPS_WORDS_LOCAL = False

USE_CUSTOM_WORDS = False
CUSTOM_WORDS = set()

INCLUDE_PERSON_NAME_CASE_ERRORS_LOCAL = True
PERSON_NAME_CASE_MIN_SCORE = 0.25
PERSON_NAME_TAGS = {"Name", "Surn", "Patr"}
USE_EXCEPTIONS_BASE_FOR_NAME_CASE = True

MAX_TEXT_LENGTH = 500000
DEBUG = False

last_request_time = time.time()
spell_check_lock = threading.Lock()

ERROR_UNKNOWN_WORD = 1
ERROR_REPEAT_WORD = 2
ERROR_CAPITALIZATION = 3
ERROR_TOO_MANY_ERRORS = 4

EXCEPTIONS_BASE_STATIC = set()
MORPH = pymorphy3.MorphAnalyzer()
CYRILLIC_WORD_RE = re.compile(r"[А-Яа-яЁё]+(?:-[А-Яа-яЁё]+)*")


def normalize_word(word: str) -> str:
    return (word or "").strip().lower()


def read_words_file(path: str) -> set:
    if not path:
        return set()

    path = os.path.abspath(os.path.expanduser(str(path).strip()))

    if not os.path.isfile(path):
        if DEBUG:
            print(f"[DEBUG] Dictionary file ignored: {path}")
        return set()

    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            with open(path, "r", encoding=encoding) as f:
                return {
                    normalize_word(line)
                    for line in f
                    if normalize_word(line)
                }
        except UnicodeDecodeError:
            continue
        except Exception as e:
            print(f"[WARN] Failed to load dictionary {path}: {e}")
            return set()

    print(f"[WARN] Failed to decode dictionary: {path}")
    return set()


def load_exceptions_base():
    global EXCEPTIONS_BASE_STATIC

    base_dir = os.path.dirname(os.path.abspath(__file__))

    paths = [
        os.path.join(base_dir, "exceptions_base.txt"),
    ]

    EXCEPTIONS_BASE_STATIC = set()

    for path in paths:
        if os.path.exists(path):
            EXCEPTIONS_BASE_STATIC = read_words_file(path)
            if DEBUG:
                print(f"[INFO] Exceptions loaded: {len(EXCEPTIONS_BASE_STATIC)} from {path}")
            return

    raise FileNotFoundError("exceptions_base.txt is missing. Run install_runtime.bat.")


def build_exceptions_for_request(user_dictionary_path: str = "") -> set:
    exceptions = set(EXCEPTIONS_BASE_STATIC)

    user_words = read_words_file(user_dictionary_path)
    if user_words:
        exceptions.update(user_words)
        if DEBUG:
            print(f"[DEBUG] User dictionary loaded: {len(user_words)} from {user_dictionary_path}")

    return exceptions


def extract_user_dictionary_path(message) -> str:
    if not isinstance(message, dict):
        return ""

    for key in ("dict", "userDictionaryPath", "user_dictionary_path", "dictionaryPath"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    payload = message.get("message")
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            for key in ("userDictionaryPath", "user_dictionary_path", "dictionaryPath", "dict"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()

    return ""


def is_all_caps(word: str) -> bool:
    letters = [ch for ch in word if ch.isalpha()]
    return bool(letters) and all(ch.isupper() for ch in letters)

def should_skip_word(word: str) -> bool:
    if not word:
        return True

    lw = normalize_word(word)

    if USE_CUSTOM_WORDS and lw in CUSTOM_WORDS:
        return True

    if IGNORE_WORDS_WITH_DIGITS_LOCAL and any(ch.isdigit() for ch in word):
        return True

    if IGNORE_ALL_CAPS_WORDS_LOCAL and is_all_caps(word):
        return True

    return False

def is_allowed_error_code(code: int) -> bool:
    if code == ERROR_UNKNOWN_WORD:
        return True
    if code == ERROR_REPEAT_WORD:
        return INCLUDE_REPEAT_WORD_ERRORS
    if code == ERROR_CAPITALIZATION:
        return INCLUDE_CAPITALIZATION_ERRORS
    return False

def split_text_for_speller(text: str):
    if not text:
        return []

    parts = text.split(";")
    result = []

    for part in parts:
        part = part.strip()
        if not part:
            continue
        part = " ".join(part.split())
        if part:
            result.append(part)

    return result


def is_person_name_part(word: str) -> bool:
    lw = normalize_word(word)
    if not lw:
        return False

    if USE_EXCEPTIONS_BASE_FOR_NAME_CASE and lw in EXCEPTIONS_BASE_STATIC:
        return True

    parses = MORPH.parse(lw)
    if not parses:
        return False

    best = parses[0]
    if best.score < PERSON_NAME_CASE_MIN_SCORE:
        return False

    return bool(set(best.tag.grammemes) & PERSON_NAME_TAGS)


def is_person_name_token(word: str) -> bool:
    if not word or not any(ch.isalpha() for ch in word):
        return False

    parts = [part for part in word.split("-") if part]
    if not parts:
        return False

    return all(is_person_name_part(part) for part in parts)


def titlecase_person_name_token(word: str) -> str:
    result = []
    for part in word.split("-"):
        if not part:
            result.append(part)
        else:
            result.append(part[:1].upper() + part[1:].lower())
    return "-".join(result)


def has_correct_person_name_case(word: str) -> bool:
    return word == titlecase_person_name_token(word)


def iter_person_name_sequences(content: str):
    tokens = []

    for match in CYRILLIC_WORD_RE.finditer(content or ""):
        word = match.group(0)

        if should_skip_word(word):
            continue

        tokens.append({
            "word": word,
            "pos": match.start(),
            "len": len(word),
            "is_name": is_person_name_token(word),
        })

    i = 0
    while i < len(tokens):
        if not tokens[i]["is_name"]:
            i += 1
            continue

        j = i + 1
        while j < len(tokens) and tokens[j]["is_name"]:
            j += 1

        if j - i >= 2:
            yield tokens[i:j]

        i = j


def iter_person_name_case_errors(content: str):
    if not INCLUDE_PERSON_NAME_CASE_ERRORS_LOCAL:
        return

    for sequence in iter_person_name_sequences(content):
        for token in sequence:
            word = token["word"]
            suggestion = titlecase_person_name_token(word)

            if word == suggestion:
                continue

            yield {
                "word": word,
                "suggestion": suggestion,
                "pos": token["pos"],
                "len": token["len"],
            }


def fragment_occurrence_key(fragment_index, word, pos):
    return (fragment_index, normalize_word(word), pos)


def add_grouped_error(grouped, word, suggestion, fragment_id, fragment_path, fragment_parent):
    key = normalize_word(word)

    if key not in grouped:
        grouped[key] = {
            "word": word,
            "suggestion": suggestion,
            "count": 1,
            "fragments": [
                {
                    'id': fragment_id,
                    "path": fragment_path,
                    "parent": fragment_parent
                }
            ]
        }
    else:
        grouped[key]["count"] += 1

        if not grouped[key]["suggestion"] and suggestion:
            grouped[key]["suggestion"] = suggestion

        grouped[key]["fragments"].append({
            'id': fragment_id,
            "path": fragment_path,
            "parent": fragment_parent
        })

def receive_full_json(client_socket):
    client_socket.settimeout(SOCKET_READ_TIMEOUT)
    buffer = bytearray()

    while True:
        try:
            chunk = client_socket.recv(SOCKET_READ_CHUNK)
        except socket.timeout:
            if buffer:
                break
            raise RuntimeError("Таймаут чтения входящего сообщения")

        if not chunk:
            break

        buffer.extend(chunk)

        if len(buffer) > MAX_INCOMING_BYTES:
            raise RuntimeError("Слишком большой входящий JSON")

    if not buffer:
        return b""

    return bytes(buffer)

def check_spelling_yandex(text, user_dictionary_path=""):
    exceptions_base = build_exceptions_for_request(user_dictionary_path)

    if DEBUG and user_dictionary_path:
        print(f"[DEBUG] User dictionary path: {user_dictionary_path}")
    if not isinstance(text, list):
        text = str(text).strip()
        if not text:
            return {"errors_count": 0, "errors_total_count": 0, "errors": []}
        text = [{"content": text, "id": "", "path": [], "parent": ""}]

    prepared_fragments = []
    total_text_length = 0

    for item in text:
        if not isinstance(item, dict):
            continue

        content = item.get("content", "")
        path = item.get("path", [])
        parent = item.get("parent", "")
        id = item.get("id", "")

        if not isinstance(content, str):
            content = str(content)

        content = content.strip()
        if not content:
            continue

        chunks = split_text_for_speller(content)
        if not chunks:
            continue

        for chunk in chunks:
            total_text_length += len(chunk)
            prepared_fragments.append({
                "content": chunk,
                "id": id,
                "path": path if isinstance(path, list) else [],
                "parent": parent
            })

    if not prepared_fragments:
        return {"errors_count": 0, "errors_total_count": 0, "errors": []}

    if total_text_length > MAX_TEXT_LENGTH:
        raise ValueError("Текст слишком длинный")

    payload = [
        ("lang", SPELLER_LANG),
        ("options", str(SPELLER_OPTIONS)),
        ("format", SPELLER_FORMAT),
    ]

    for fragment in prepared_fragments:
        payload.append(("text", fragment["content"]))
    if DEBUG:
        print("[DEBUG] Input:", payload)
    response = requests.post(
        YANDEX_SPELLER_URL,
        data=payload,
        timeout=SPELLER_TIMEOUT
    )
    response.raise_for_status()

    data = response.json()
    if DEBUG:
        print("[DEBUG] YandexSpeller:", data)
    grouped = OrderedDict()
    total_error_occurrences = 0
    seen_error_occurrences = set()

    for idx, chunk_errors in enumerate(data):
        if not isinstance(chunk_errors, list):
            continue

        if idx >= len(prepared_fragments):
            continue

        fragment = prepared_fragments[idx]
        fragment_path = fragment["path"]
        fragment_parent = fragment["parent"]
        fragment_id = fragment["id"]

        for item in chunk_errors:
            if not isinstance(item, dict):
                continue

            code = item.get("code")
            word = (item.get("word") or "").strip()
            suggestions = item.get("s") or []

            if not word:
                continue

            if not is_allowed_error_code(code):
                continue

            if should_skip_word(word):
                continue

            key = normalize_word(word)

            if key in exceptions_base:
                continue

            suggestion = suggestions[0] if suggestions else ""
            occurrence_key = fragment_occurrence_key(idx, word, item.get("pos"))
            if occurrence_key in seen_error_occurrences:
                continue
            seen_error_occurrences.add(occurrence_key)

            add_grouped_error(
                grouped,
                word,
                suggestion,
                fragment_id,
                fragment_path,
                fragment_parent
            )
            total_error_occurrences += 1

    for idx, fragment in enumerate(prepared_fragments):
        fragment_path = fragment["path"]
        fragment_parent = fragment["parent"]
        fragment_id = fragment["id"]

        for item in iter_person_name_case_errors(fragment["content"]):
            word = item["word"]
            suggestion = item["suggestion"]
            occurrence_key = fragment_occurrence_key(idx, word, item.get("pos"))
            if occurrence_key in seen_error_occurrences:
                continue
            seen_error_occurrences.add(occurrence_key)

            add_grouped_error(
                grouped,
                word,
                suggestion,
                fragment_id,
                fragment_path,
                fragment_parent
            )
            total_error_occurrences += 1

    return {
        "errors_count": len(grouped),
        "errors_total_count": total_error_occurrences,
        "errors": list(grouped.values())
    }


def send_data_to_jsx(obj):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect((API_HOST, API_PORT_SEND))
            s.sendall(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    except Exception:
        pass

def handle_client(client_socket, server):
    global last_request_time

    try:
        with client_socket:
            raw = receive_full_json(client_socket)
            if not raw:
                return

            message = json.loads(raw.decode("utf-8"))
            msg_type = message.get("type")
            last_request_time = time.time()

            if msg_type == "handshake":
                send_data_to_jsx({"type": "answer", "message": "success"})

            elif msg_type == "spell_check":
                if not spell_check_lock.acquire(blocking=False):
                    send_data_to_jsx({
                        "type": "error",
                        "message": "Spell check is busy"
                    })
                    return

                try:
                    text = message.get("message", "")
                    user_dictionary_path = extract_user_dictionary_path(message)
                    result = check_spelling_yandex(text, user_dictionary_path)
                    if DEBUG:
                        print("[DEBUG] Result:", result)
                    send_data_to_jsx({
                        "type": "answer",
                        "message": result
                    })
                finally:
                    spell_check_lock.release()

            elif msg_type == "exit":
                try:
                    server.close()
                except Exception:
                    pass
                os._exit(0)

            else:
                send_data_to_jsx({
                    "type": "error",
                    "message": f"Неизвестный тип сообщения: {msg_type}"
                })

    except Exception as e:
        send_data_to_jsx({
            "type": "error",
            "message": str(e)
        })


def timeout_watcher():
    global last_request_time
    while True:
        time.sleep(5)
        if time.time() - last_request_time > TIMEOUT:
            os._exit(0)


def start_server():
    print(f"[START] Сервер {API_HOST}:{API_PORT_LISTEN}")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((API_HOST, API_PORT_LISTEN))
    server.listen(20)

    threading.Thread(target=timeout_watcher, daemon=True).start()

    print("[READY] Сервер слушает порт")
    send_data_to_jsx({"type": "answer", "message": "success"})

    while True:
        client_socket, addr = server.accept()
        threading.Thread(
            target=handle_client,
            args=(client_socket, server),
            daemon=True
        ).start()


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        load_exceptions_base()
        assert EXCEPTIONS_BASE_STATIC, "Base dictionary is empty"
        assert MORPH.parse("проверка")
        print(f"OK - base dictionary: {len(EXCEPTIONS_BASE_STATIC)} words")
    else:
        if os.path.isdir(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "install.lock")):
            raise SystemExit(1)
        try:
            load_exceptions_base()
            start_server()
        except Exception as exc:
            # Report startup errors without logging the document text.
            send_data_to_jsx({"type": "error", "message": str(exc)})
            raise