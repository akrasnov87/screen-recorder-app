"""Мост синхронизации справочников/настроек с серверным Config API (этап 6).

Принципы работы:
  • Локальный config.json остаётся рабочим источником для UI — весь
    существующий код читает его как раньше. Мост лишь синхронизирует
    ОБЩИЕ секции с сервером (PostgreSQL):
      – справочники: projects, categories, tags, employees, prompts,
        name_templates, glossary.terms;
      – настройки-секции: transcribe, summarizer, bitrix, tfs, scrum
        (плоские ключ-значение, значения — JSON);
      – скалярные defaults: default_project, default_chat_id,
        glossary.send_to_summarizer, glossary.send_to_deepseek.
  • Pull (при старте): GET /api/v1/config → сервер главенствует для
    общих секций → merge в локальный config → сохранение.
  • Push (при каждом save()): diff общих секций с кэшем последнего
    состояния сервера → PUT изменённых коллекций/ключей.
  • Кэш: <config_dir>/server_config_cache.json — последнее известное
    состояние сервера (для diff и офлайн-работы).
  • Все сетевые операции синхронные (urllib), с коротким таймаутом;
    ЛЮБЫЕ ошибки глотаются и логируются — синхронизация никогда не
    роняет приложение (офлайн-режим = работаем с локальным config).

Форматы преобразования (клиент ↔ сервер):
  projects:   {name, chat_id}                ↔ +sort_order, is_active
  categories: {name}                         ↔ +sort_order, is_active
  tags:       {name, color}                  ↔ +sort_order
  employees:  {name, chat_id}                ↔ +is_active
  prompts:    {name, text, summary_prompt?}  ↔ {name, text, kind, payload}
  templates:  {label, template}              ↔ +sort_order
  glossary:   {term, description}            ↔ то же
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # логгер приложения (без него — no-op)
    from .logger import get_logger

    log = get_logger(__name__)
except Exception:  # pragma: no cover
    import logging

    log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Маппинг settings-ключей сервера на пути локального config
# ---------------------------------------------------------------------------
# ключ сервера → путь в локальном config (кортеж ключей секций)
SETTINGS_SECTION_MAP: Dict[str, Tuple[str, ...]] = {
    "transcribe": ("transcribe",),
    "summarizer": ("summarizer",),
    "bitrix": ("bitrix",),
    "tfs": ("tfs",),
    "scrum": ("scrum",),
}

# скалярные ключи: имя серверного ключа → путь в локальном config
SETTINGS_SCALAR_MAP: Dict[str, Tuple[str, ...]] = {
    "default_project": ("default_project",),
    "default_chat_id": ("default_chat_id",),
    "glossary.send_to_summarizer": ("glossary", "send_to_summarizer"),
    "glossary.send_to_deepseek": ("glossary", "send_to_deepseek"),
}

# Служебный проект старого механизма синхронизации справочников
# (записи-конфиги в проекте «_config»). Не является частью
# справочника проектов — никогда не пушить и не применять из
# серверного среза (защита от фантомного проекта в настройках).
_SERVICE_PROJECT_NAME = "_config"


def _get_path(cfg: Dict[str, Any], path: Tuple[str, ...]) -> Any:
    node: Any = cfg
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _set_path(cfg: Dict[str, Any], path: Tuple[str, ...], value: Any) -> None:
    node = cfg
    for key in path[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[path[-1]] = value


def _norm(value: Any) -> str:
    """Каноническая сериализация для сравнения (diff)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      default=str)


# ---------------------------------------------------------------------------
# Преобразование коллекций клиент ↔ сервер
# ---------------------------------------------------------------------------
def collections_from_config(cfg: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Справочники локального config в формате PUT /config/{collection}."""
    metadata = cfg.get("metadata") or {}
    glossary = cfg.get("glossary") or {}

    projects = [
        {"name": str(p.get("name") or ""), "chat_id": str(p.get("chat_id") or ""),
         "sort_order": i, "is_active": True}
        for i, p in enumerate(cfg.get("projects") or [])
        if isinstance(p, dict) and p.get("name")
        and str(p.get("name")) != _SERVICE_PROJECT_NAME
    ]
    categories = [
        {"name": str(c.get("name") or ""), "sort_order": i, "is_active": True}
        for i, c in enumerate(cfg.get("categories") or [])
        if isinstance(c, dict) and c.get("name")
    ]
    tags = [
        {"name": str(t.get("name") or ""), "color": str(t.get("color") or ""),
         "sort_order": i}
        for i, t in enumerate(cfg.get("tags") or [])
        if isinstance(t, dict) and t.get("name")
    ]
    employees = [
        {"name": str(e.get("name") or ""), "chat_id": str(e.get("chat_id") or ""),
         "is_active": True}
        for e in (cfg.get("employees") or [])
        if isinstance(e, dict) and e.get("name")
    ]
    prompts = []
    for i, p in enumerate(metadata.get("prompts") or []):
        if not isinstance(p, dict) or not p.get("name"):
            continue
        item: Dict[str, Any] = {
            "name": str(p["name"]),
            "text": str(p.get("text") or ""),
            "kind": "library",
            "sort_order": i,
        }
        extra = {k: v for k, v in p.items()
                 if k not in ("name", "text", "kind", "sort_order")
                 and v not in (None, "", {}, [])}
        if extra:
            item["payload"] = extra
        prompts.append(item)
    name_templates = [
        {"label": str(t.get("label") or ""), "template": str(t.get("template") or ""),
         "sort_order": i}
        for i, t in enumerate(metadata.get("name_templates") or [])
        if isinstance(t, dict) and t.get("template")
    ]
    glossary_terms = [
        {"term": str(g.get("term") or ""), "description": str(g.get("description") or "")}
        for g in (glossary.get("terms") or [])
        if isinstance(g, dict) and g.get("term")
    ]

    return {
        "projects": projects,
        "categories": categories,
        "tags": tags,
        "employees": employees,
        "prompts": prompts,
        "name_templates": name_templates,
        "glossary": glossary_terms,
    }


def _merge_projects(
    server_items: List[Dict[str, Any]],
    local_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Слияние справочника проектов при применении серверного среза.

    Сервер главенствует (состав и порядок проектов), но с двумя
    защитами:
      • служебный проект «_config» (старый механизм записей-конфигов)
        исключается — это не часть справочника;
      • если server-side chat_id пуст, а локальный (по имени) непуст —
        сохраняется локальный. Это защита от затирания номеров чатов
        пустыми значениями, когда серверная копия не заполнена
        (инцидент 2026-12-17: миграция не перенесла chat_id в таблицу
        projects, и pull при старте обнулил локальные значения).
    """
    local_by_name = {
        str(p.get("name") or ""): p
        for p in local_items if isinstance(p, dict)
    }
    merged: List[Dict[str, Any]] = []
    for item in server_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if name == _SERVICE_PROJECT_NAME:
            continue
        item = dict(item)
        if not str(item.get("chat_id") or ""):
            loc = local_by_name.get(name)
            loc_chat = str(loc.get("chat_id") or "") if loc else ""
            if loc_chat:
                item["chat_id"] = loc_chat
        merged.append(item)
    return merged


def apply_snapshot(snapshot: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    """
    Применяет срез сервера к локальному config (сервер главенствует).

    Возвращает True, если config изменён.
    """
    changed = False

    def _replace(section: str, items: List[Dict[str, Any]]) -> None:
        nonlocal changed
        if not isinstance(items, list):
            return
        new = [dict(i) for i in items if isinstance(i, dict)]
        if _norm(new) != _norm(cfg.get(section) or []):
            cfg[section] = new
            changed = True

    # проекты — с защищённым слиянием (фильтр «_config» + сохранение
    # непустых локальных chat_id при пустых серверных)
    server_projects = snapshot.get("projects")
    if isinstance(server_projects, list):
        local_projects = cfg.get("projects") or []
        merged = _merge_projects(server_projects, local_projects)
        if _norm(merged) != _norm(local_projects):
            cfg["projects"] = merged
            changed = True

    _replace("categories", snapshot.get("categories") or [])
    _replace("tags", snapshot.get("tags") or [])
    _replace("employees", snapshot.get("employees") or [])

    # prompts: серверный вид → локальный (payload.summary_prompt → поле)
    server_prompts = snapshot.get("prompts")
    if isinstance(server_prompts, list):
        local_prompts: List[Dict[str, Any]] = []
        for p in server_prompts:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            item: Dict[str, Any] = {
                "name": str(p["name"]),
                "text": str(p.get("text") or ""),
            }
            payload = p.get("payload")
            if isinstance(payload, dict):
                for k, v in payload.items():
                    if k not in item and v not in (None, "", {}, []):
                        item[k] = v
            local_prompts.append(item)
        metadata = cfg.setdefault("metadata", {})
        if _norm(local_prompts) != _norm(metadata.get("prompts") or []):
            metadata["prompts"] = local_prompts
            changed = True

    server_templates = snapshot.get("name_templates")
    if isinstance(server_templates, list):
        local_templates = [
            {"label": str(t.get("label") or ""),
             "template": str(t.get("template") or "")}
            for t in server_templates
            if isinstance(t, dict) and t.get("template")
        ]
        metadata = cfg.setdefault("metadata", {})
        if _norm(local_templates) != _norm(metadata.get("name_templates") or []):
            metadata["name_templates"] = local_templates
            changed = True

    server_glossary = snapshot.get("glossary")
    if isinstance(server_glossary, list):
        local_terms = [
            {"term": str(g.get("term") or ""),
             "description": str(g.get("description") or "")}
            for g in server_glossary
            if isinstance(g, dict) and g.get("term")
        ]
        glossary = cfg.setdefault("glossary", {})
        if _norm(local_terms) != _norm(glossary.get("terms") or []):
            glossary["terms"] = local_terms
            changed = True

    # settings-секции и скаляры
    settings = snapshot.get("settings") or {}
    if isinstance(settings, dict):
        for key, path in SETTINGS_SECTION_MAP.items():
            if key not in settings:
                continue
            raw = settings[key]
            try:
                value = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            if not isinstance(value, dict):
                continue
            if _norm(value) != _norm(_get_path(cfg, path)):
                _set_path(cfg, path, value)
                changed = True
        for key, path in SETTINGS_SCALAR_MAP.items():
            if key not in settings:
                continue
            raw = settings[key]
            current = _get_path(cfg, path)
            # скаляры храним строками; булевы — "true"/"false"
            if isinstance(current, bool):
                expected = "true" if current else "false"
            else:
                expected = "" if current is None else str(current)
            if str(raw) != expected:
                _set_path(cfg, path, _coerce_scalar(raw))
                changed = True

    return changed


def _coerce_scalar(raw: Any) -> Any:
    """Строковое значение настроек → тип локального config."""
    if isinstance(raw, bool):
        return raw
    s = str(raw)
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    return s


def settings_values_from_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Общие настройки локального config в формате PUT /config/settings."""
    values: Dict[str, Any] = {}
    for key, path in SETTINGS_SECTION_MAP.items():
        value = _get_path(cfg, path)
        if isinstance(value, dict):
            values[key] = _norm(value)  # JSON-строка
    for key, path in SETTINGS_SCALAR_MAP.items():
        value = _get_path(cfg, path)
        if value is not None:
            values[key] = str(value).lower() if isinstance(value, bool) else str(value)
    return values


# ---------------------------------------------------------------------------
# Мост
# ---------------------------------------------------------------------------
class ServerConfigBridge:
    """Синхронизация общих секций config.json с серверным Config API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        cache_path: str | Path,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.cache_path = Path(cache_path)
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    @classmethod
    def from_config(
        cls,
        cfg: Dict[str, Any],
        cache_path: str | Path | None = None,
    ) -> "ServerConfigBridge":
        sync_cfg = cfg.get("sync") or {}
        if cache_path is None:
            from .platform_utils import default_config_dir

            cache_path = (
                Path(default_config_dir()) / "server_config_cache.json"
            )
        return cls(
            base_url=str(sync_cfg.get("base_url") or ""),
            api_key=str(sync_cfg.get("api_key") or ""),
            cache_path=cache_path,
        )

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
    ) -> Optional[Any]:
        url = f"{self.base_url}/api/v1{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") \
            if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-API-Key", self.api_key)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = resp.read().decode("utf-8")
                return json.loads(payload) if payload else None
        except urllib.error.HTTPError as exc:
            log.warning("Config API %s %s → HTTP %d: %s",
                        method, path, exc.code, exc.read()[:200])
            return None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("Config API %s %s недоступен: %s", method, path, exc)
            return None

    # ------------------------------------------------------------------
    # Кэш последнего состояния сервера
    # ------------------------------------------------------------------
    def load_cache(self) -> Dict[str, Any]:
        try:
            if self.cache_path.is_file():
                return json.loads(
                    self.cache_path.read_text(encoding="utf-8")
                ) or {}
        except (OSError, ValueError) as exc:
            log.warning("Кэш config не читается (%s): %s",
                        self.cache_path, exc)
        return {}

    def save_cache(self, state: Dict[str, Any]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(state, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            tmp.replace(self.cache_path)
        except OSError as exc:
            log.warning("Кэш config не сохранён: %s", exc)

    # ------------------------------------------------------------------
    # Публичные операции
    # ------------------------------------------------------------------
    def fetch(self) -> Optional[Dict[str, Any]]:
        """GET /config → срез сервера (None при ошибке)."""
        if not self.configured:
            return None
        return self._request("GET", "/config")

    def pull(self, cfg: Dict[str, Any]) -> bool:
        """Pull: сервер → локальный config. True — config изменён."""
        snapshot = self.fetch()
        if snapshot is None:
            return False
        changed = apply_snapshot(snapshot, cfg)
        if changed:
            # кэш обновляем срезом сервера + текущие settings
            self.save_cache({
                "collections": {
                    name: _norm(items)
                    for name, items in
                    collections_from_config(cfg).items()
                },
                "settings": {
                    key: _norm(value)
                    for key, value in settings_values_from_config(cfg).items()
                },
            })
            log.info("Config: применены справочники с сервера "
                     "(изменений: %s)", "да" if changed else "нет")
        return changed

    def diff_and_push(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Push изменённых относительно кэша коллекций/настроек."""
        summary: Dict[str, Any] = {"collections": {}, "settings": 0,
                                   "errors": []}
        if not self.configured:
            return summary

        cache = self.load_cache()
        cached_collections = cache.get("collections") or {}
        cached_settings = cache.get("settings") or {}

        new_collections = collections_from_config(cfg)
        new_settings = settings_values_from_config(cfg)

        # --- коллекции ---
        for name, items in new_collections.items():
            current_norm = _norm(items)
            if cached_collections.get(name) == current_norm:
                continue
            result = self._request("PUT", f"/config/{name}",
                                   {"items": items})
            if result is None:
                summary["errors"].append(name)
                continue
            cached_collections[name] = current_norm
            summary["collections"][name] = result

        # --- настройки ---
        changed_settings = {
            key: value for key, value in new_settings.items()
            if cached_settings.get(key) != _norm(value)
        }
        if changed_settings:
            result = self._request("PUT", "/config/settings",
                                   {"values": changed_settings,
                                    "scope": "global"})
            if result is None:
                summary["errors"].append("settings")
            else:
                summary["settings"] = result.get("written", 0)
                for key in changed_settings:
                    cached_settings[key] = _norm(changed_settings[key])

        if not summary["errors"]:
            self.save_cache({
                "collections": cached_collections,
                "settings": cached_settings,
            })
        return summary

    def push_all(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Мастер импорта: выгрузить ВСЕ справочники и настройки."""
        summary: Dict[str, Any] = {"collections": {}, "settings": 0,
                                   "errors": []}
        if not self.configured:
            return summary

        for name, items in collections_from_config(cfg).items():
            result = self._request("PUT", f"/config/{name}",
                                   {"items": items})
            if result is None:
                summary["errors"].append(name)
            else:
                summary["collections"][name] = result

        values = settings_values_from_config(cfg)
        if values:
            result = self._request("PUT", "/config/settings",
                                   {"values": values, "scope": "global"})
            if result is None:
                summary["errors"].append("settings")
            else:
                summary["settings"] = result.get("written", 0)

        if not summary["errors"]:
            cache = self.load_cache()
            cache["collections"] = {
                name: _norm(items)
                for name, items in collections_from_config(cfg).items()
            }
            cache["settings"] = {
                key: _norm(value)
                for key, value in values.items()
            }
            self.save_cache(cache)
        return summary