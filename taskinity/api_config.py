#!/usr/bin/env python3
"""
Konfiguracja, rejestracja i wywołania przepływów dla API Taskinity.
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from taskinity.core.taskinity_core import parse_dsl, run_flow_from_dsl
from taskinity.flow_dsl import load_dsl
from taskinity.utils import setup_logger, timed_execution

logger = setup_logger("taskinity.api", level=logging.INFO)

BASE_DIR = Path(__file__).parent.parent
DSL_DIR = BASE_DIR / "dsl_definitions"
API_CONFIG_FILE = BASE_DIR / "config" / "api_config.json"

os.makedirs(DSL_DIR, exist_ok=True)
os.makedirs(API_CONFIG_FILE.parent, exist_ok=True)

DEFAULT_API_CONFIG = {
    "host": "0.0.0.0",
    "port": 8000,
    "debug": False,
    "allowed_origins": ["*"],
    "api_prefix": "/api/v1",
    "require_auth": False,
    "auth_token": "",
    "exposed_flows": [],
}


def load_api_config() -> Dict[str, Any]:
    """Ładuje konfigurację API."""
    if not os.path.exists(API_CONFIG_FILE):
        with open(API_CONFIG_FILE, "w") as f:
            json.dump(DEFAULT_API_CONFIG, f, indent=4)
        return dict(DEFAULT_API_CONFIG)

    try:
        with open(API_CONFIG_FILE, "r") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Błąd ładowania konfiguracji API: {str(e)}")
        return dict(DEFAULT_API_CONFIG)


def save_api_config(config: Dict[str, Any]) -> None:
    """Zapisuje konfigurację API."""
    try:
        with open(API_CONFIG_FILE, "w") as f:
            json.dump(config, f, indent=4)
    except Exception as e:
        logger.error(f"Błąd zapisywania konfiguracji API: {str(e)}")


def _resolve_dsl_path(flow_id: str) -> Path | str:
    if os.path.isabs(flow_id) and os.path.exists(flow_id):
        return flow_id
    dsl_file = DSL_DIR / f"{flow_id}.taskinity"
    if not os.path.exists(dsl_file):
        raise FileNotFoundError(f"Nie znaleziono przepływu: {flow_id}")
    return dsl_file


def expose_flow(flow_id: str) -> bool:
    """Udostępnia przepływ jako endpoint API."""
    config = load_api_config()
    try:
        _resolve_dsl_path(flow_id)
    except FileNotFoundError:
        logger.error(f"Nie znaleziono przepływu: {flow_id}")
        return False

    if flow_id not in config["exposed_flows"]:
        config["exposed_flows"].append(flow_id)
        save_api_config(config)
        logger.info(f"Udostępniono przepływ: {flow_id}")
    return True


def unexpose_flow(flow_id: str) -> bool:
    """Usuwa udostępnienie przepływu."""
    config = load_api_config()
    if flow_id in config["exposed_flows"]:
        config["exposed_flows"].remove(flow_id)
        save_api_config(config)
        logger.info(f"Usunięto udostępnienie przepływu: {flow_id}")
        return True
    return False


def list_exposed_flows() -> List[str]:
    """Zwraca listę udostępnionych przepływów."""
    return load_api_config()["exposed_flows"]


@timed_execution
def execute_flow_api(flow_id: str, input_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Wykonuje przepływ przez API."""
    start_time = datetime.now()
    try:
        dsl_content = load_dsl(str(_resolve_dsl_path(flow_id)))
        result = run_flow_from_dsl(dsl_content, input_data or {})
        end_time = datetime.now()
        return {
            "flow_id": flow_id,
            "status": "SUCCESS",
            "result": result,
            "execution_time": (end_time - start_time).total_seconds(),
            "timestamp": end_time.isoformat(),
        }
    except Exception as e:
        end_time = datetime.now()
        logger.error(f"Błąd wykonania przepływu {flow_id}: {str(e)}")
        return {
            "flow_id": flow_id,
            "status": "ERROR",
            "result": {"error": str(e)},
            "execution_time": (end_time - start_time).total_seconds(),
            "timestamp": end_time.isoformat(),
        }


def get_flow_definition(flow_id: str) -> Dict[str, Any]:
    """Zwraca definicję przepływu."""
    try:
        dsl_content = load_dsl(str(_resolve_dsl_path(flow_id)))
        flow_def = parse_dsl(dsl_content)
        return {
            "flow_id": flow_id,
            "name": flow_def.get("name", ""),
            "description": flow_def.get("description", ""),
            "tasks": list(flow_def.get("tasks", {}).keys()),
            "connections": flow_def.get("connections", []),
        }
    except Exception as e:
        logger.error(f"Błąd pobierania definicji przepływu {flow_id}: {str(e)}")
        return {"flow_id": flow_id, "error": str(e)}
