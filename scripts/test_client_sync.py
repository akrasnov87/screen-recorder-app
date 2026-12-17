#!/usr/bin/env python3
"""End-to-end тест синхронизации справочников клиент ↔ сервер (этап 6).

Поднимает РЕАЛЬНЫЙ screc-server (db-режим) из соседнего каталога
../screc-server и проверяет мост src/server_config.py + хуки
ConfigManager:

  1. push_all (мастер импорта): локальные справочники → сервер;
  2. pull при старте ConfigManager: серверные справочники → локальный
     config (сервер главенствует);
  3. push при save(): изменение тега → PUT на сервер (diff);
  4. повторный save() без изменений → без PUT (идемпотентность);
  5. офлайн: сервер недоступен → ConfigManager работает, не падает;
  6. очистка серверных тестовых данных.

Запуск (из каталога screen-recorder-app, python с зависимостями
keyring+cryptography — подходит venv соседнего screc-server):
    /path/to/screc-server/.venv/bin/python scripts/test_client_sync.py
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
SERVER_ROOT = APP_ROOT.parent / "screc-server"
PORT = 8123
BASE_URL = f"http://127.0.0.1:{PORT}"
API_KEY = "test-key"

sys.path.insert(0, str(APP_ROOT))

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "OK " if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def api(method: str, path: str, body: dict | None = None):
    url = f"{BASE_URL}/api/v1{path}"
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-API-Key", API_KEY)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = resp.read().decode()
            return resp.status, (json.loads(payload) if payload else None)
    except urllib.error.HTTPError as exc:
        return exc.code, None


def wait_health(timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE_URL}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.5)
    return False


def start_server() -> subprocess.Popen:
    env = os.environ.copy()
    env.update({
        "SCREC_STORAGE_MODE": "db",
        "SCREC_API_KEY": API_KEY,
        "SCREC_DATA_ROOT": "./data",
        "SCREC_LOG_ROOT": "./logs",
        "SCREC_VIEW_RATE_LIMIT_PER_MIN": "0",
    })
    proc = subprocess.Popen(
        [str(SERVER_ROOT / ".venv" / "bin" / "uvicorn"),
         "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=str(SERVER_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=os.setsid,
    )
    return proc


def main() -> int:
    if not (SERVER_ROOT / ".venv" / "bin" / "uvicorn").is_file():
        print(f"Нет venv сервера: {SERVER_ROOT}/.venv")
        return 2

    proc = start_server()
    try:
        if not wait_health():
            print("Сервер не поднялся")
            return 2
        print(f"Сервер запущен: {BASE_URL} (pid {proc.pid})")

        # --- исходное состояние сервера (для очистки) ---
        _, cfg0 = api("GET", "/config")
        orig_projects = cfg0["projects"] if cfg0 else []
        orig_tags = cfg0["tags"] if cfg0 else []
        orig_categories = cfg0["categories"] if cfg0 else []

        tmp_root = Path(tempfile.mkdtemp(prefix="srec_sync_test_"))
        try:
            # ----------------------------------------------------------
            # 1. Мастер импорта: локальный config → сервер
            # ----------------------------------------------------------
            from src.config_manager import ConfigManager

            cfg1_path = tmp_root / "client1" / "config.json"
            cm1 = ConfigManager(config_path=str(cfg1_path))
            # sync настроен на тестовый сервер — save() сделает авто-push
            cm1.config["sync"] = {
                "enabled": True, "base_url": BASE_URL, "api_key": API_KEY,
            }
            cm1.config["projects"] = [{"name": "ЛокальныйПроект", "chat_id": "777"}]
            cm1.config["tags"] = [{"name": "локтег", "color": "#AABBCC"}]
            cm1.config["categories"] = [{"name": "ЛокальнаяКатегория"}]
            cm1.save()  # авто-push изменённых коллекций (кэш пуст → всё)

            _, snap = api("GET", "/config")
            names = {p["name"] for p in snap["projects"]}
            check("save→auto-push: ЛокальныйПроект на сервере",
                  "ЛокальныйПроект" in names)
            tag_names = {t["name"] for t in snap["tags"]}
            check("save→auto-push: локтег на сервере", "локтег" in tag_names)

            # явный мастер импорта (push_all) — идемпотентен
            summary = cm1.push_config_to_server(import_all=True)
            check("push_all: без ошибок",
                  "error" not in summary and not summary.get("errors"),
                  str(summary))
            check("push_all: коллекции на месте",
                  isinstance(summary.get("collections"), dict)
                  and len(summary["collections"]) >= 3, str(summary))

            # ----------------------------------------------------------
            # 2. Pull при старте: новый клиент с настроенным sync
            # ----------------------------------------------------------
            cfg2_path = tmp_root / "client2" / "config.json"
            cm2 = ConfigManager(config_path=str(cfg2_path))
            cm2.config_path = cfg2_path  # (на случай внутренней логики)
            # ConfigManager уже загрузился без sync → настраиваем и
            # дёргаем pull явно (имитация «второй машины»)
            cm2.config["sync"] = {
                "enabled": True, "base_url": BASE_URL, "api_key": API_KEY,
            }
            changed = cm2.pull_config_from_server()
            check("pull: config изменён", changed is True)
            proj_names = {p.get("name") for p in cm2.config.get("projects", [])}
            check("pull: ЛокальныйПроект приехал с сервера",
                  "ЛокальныйПроект" in proj_names, str(proj_names))
            check("pull: серверные dev-проекты тоже",
                  "vNext" in proj_names)
            check("кэш моста создан рядом с config",
                  (tmp_root / "client2" / "server_config_cache.json").is_file())

            # ----------------------------------------------------------
            # 3. Push при save(): новый тег → сервер
            # ----------------------------------------------------------
            cm2.config.setdefault("tags", []).append(
                {"name": "новый_тег", "color": "#112233"}
            )
            cm2.save()
            time.sleep(0.3)  # push синхронный, но на всякий случай
            _, snap2 = api("GET", "/config")
            check("save→push: новый_тег на сервере",
                  any(t["name"] == "новый_тег" for t in snap2["tags"]))

            # ----------------------------------------------------------
            # 4. Идемпотентность: повторный push без изменений
            # ----------------------------------------------------------
            summary2 = cm2.push_config_to_server(import_all=False)
            check("diff-push без изменений: пусто",
                  not summary2.get("collections")
                  and summary2.get("settings", 0) == 0
                  and not summary2.get("errors"), str(summary2))

            # ----------------------------------------------------------
            # 5. Офлайн: сервер недоступен — не падаем
            # ----------------------------------------------------------
            cfg3_path = tmp_root / "client3" / "config.json"
            os.environ["SCREC_OFFLINE_TEST"] = "1"
            cm3 = ConfigManager(config_path=str(cfg3_path))
            cm3.config["sync"] = {
                "enabled": True,
                "base_url": "http://127.0.0.1:1",  # заведомо мёртвый порт
                "api_key": API_KEY,
            }
            cm3.config["projects"] = [{"name": "ОфлайнПроект"}]
            try:
                cm3.save()  # push в пустоту — не должен бросить
                offline_ok = True
            except Exception as exc:  # noqa: BLE001
                offline_ok = False
                print("   исключение:", exc)
            check("офлайн: save() не упал", offline_ok)
            check("офлайн: локальный config сохранён",
                  cfg3_path.is_file()
                  and json.loads(cfg3_path.read_text())
                  .get("projects", [{}])[0].get("name") == "ОфлайнПроект")
            # pull при мёртвом сервере
            changed3 = cm3.pull_config_from_server()
            check("офлайн: pull вернул False без исключения",
                  changed3 is False)

            # ----------------------------------------------------------
            # 6. Очистка сервера: возврат исходных списков
            # ----------------------------------------------------------
            api("PUT", "/config/projects", {"items": orig_projects})
            api("PUT", "/config/tags", {"items": orig_tags})
            api("PUT", "/config/categories", {"items": orig_categories})
            _, snap3 = api("GET", "/config")
            check("очистка: проекты восстановлены",
                  {p["name"] for p in snap3["projects"]}
                  == {p["name"] for p in orig_projects})
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)
    finally:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        print("Сервер остановлен")

    print()
    if FAILURES:
        print(f"ПРОВАЛЕНО: {len(FAILURES)}: {FAILURES}")
        return 1
    print("ВСЕ ПРОВЕРКИ КЛИЕНТСКОЙ СИНХРОНИЗАЦИИ ПРОЙДЕНЫ")
    return 0


if __name__ == "__main__":
    sys.exit(main())