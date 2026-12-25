#!/usr/bin/env python3
"""Parser, status model, and filesystem storage helpers for Taskinity flow DSL."""

import json
import logging
import os
import re
from enum import Enum
from typing import Any, Dict, List

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("taskinity")

FLOW_DIR = os.getenv("FLOW_DIR", os.path.join(os.path.dirname(__file__), "..", "flows"))
LOG_DIR = os.getenv("LOG_DIR", os.path.join(os.path.dirname(__file__), "..", "logs"))
os.makedirs(FLOW_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)


class FlowStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


def save_flow(flow_info: Dict[str, Any]) -> None:
    """Zapisuje informacje o przepływie do pliku JSON."""
    flow_id = flow_info["flow_id"]
    with open(os.path.join(FLOW_DIR, f"{flow_id}.json"), "w") as f:
        json.dump(flow_info, f, indent=2)


def load_flow(flow_id: str) -> Dict[str, Any]:
    """Wczytuje informacje o przepływie z pliku JSON."""
    with open(os.path.join(FLOW_DIR, f"{flow_id}.json"), "r") as f:
        return json.load(f)


def list_flows() -> List[Dict[str, Any]]:
    """Zwraca listę wszystkich przepływów."""
    flows = []
    for filename in os.listdir(FLOW_DIR):
        if filename.endswith(".json"):
            try:
                with open(os.path.join(FLOW_DIR, filename), "r") as f:
                    flows.append(json.load(f))
            except Exception as e:
                logger.error(f"Błąd wczytywania przepływu {filename}: {str(e)}")
    flows.sort(key=lambda x: x.get("start_time", ""), reverse=True)
    return flows


def parse_dsl(dsl_text: str) -> Dict[str, Any]:
    """Parsuje tekst DSL do struktury przepływu."""
    flow_match = re.search(r"flow\s+(\w+):", dsl_text)
    if not flow_match:
        raise ValueError("Nieprawidłowy format DSL: brak definicji przepływu")

    flow_name = flow_match.group(1)
    desc_match = re.search(r'description:\s*"([^"]+)"', dsl_text)
    flow_description = desc_match.group(1) if desc_match else ""

    connections = []
    for line in dsl_text.split("\n"):
        line = line.strip()
        if "->" in line:
            parts = line.split("->")
            if len(parts) != 2:
                continue
            source = parts[0].strip()
            targets_str = parts[1].strip()
            if targets_str.startswith("[") and targets_str.endswith("]"):
                targets = [t.strip() for t in targets_str[1:-1].split(",")]
            else:
                targets = [targets_str]
            for target in targets:
                connections.append((source, target))

    return {
        "name": flow_name,
        "description": flow_description,
        "connections": connections,
    }


def save_dsl(dsl_text: str, filename: str) -> None:
    """Zapisuje tekst DSL do pliku."""
    dsl_dir = os.path.join(os.path.dirname(__file__), "..", "dsl_definitions")
    os.makedirs(dsl_dir, exist_ok=True)
    with open(os.path.join(dsl_dir, filename), "w") as f:
        f.write(dsl_text)


def load_dsl(filename: str) -> str:
    """Wczytuje tekst DSL z pliku."""
    if os.path.isabs(filename):
        if os.path.exists(filename):
            with open(filename, "r") as f:
                return f.read()
    else:
        dsl_dir = os.path.join(os.path.dirname(__file__), "..", "dsl_definitions")
        dsl_path = os.path.join(dsl_dir, filename)
        if os.path.exists(dsl_path):
            with open(dsl_path, "r") as f:
                return f.read()
    raise FileNotFoundError(f"Nie znaleziono pliku DSL: {filename}")


def list_dsl_files() -> List[str]:
    """Zwraca listę wszystkich plików DSL."""
    dsl_dir = os.path.join(os.path.dirname(__file__), "..", "dsl_definitions")
    os.makedirs(dsl_dir, exist_ok=True)
    return [f for f in os.listdir(dsl_dir) if not f.startswith(".")]
