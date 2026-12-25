#!/usr/bin/env python3
"""
Taskinity - prosty framework do definiowania przepływów za pomocą dekoratorów i DSL.
Pozwala na łatwe łączenie funkcji w przepływy i monitorowanie ich wykonania.
"""

import functools
import inspect
import time
import traceback
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from taskinity.flow_dsl_parser import (
    FLOW_DIR,
    LOG_DIR,
    FlowStatus,
    list_dsl_files,
    list_flows,
    load_dsl,
    load_flow,
    logger,
    parse_dsl,
    save_dsl,
    save_flow,
)

# Rejestr wszystkich zarejestrowanych funkcji
REGISTRY = {}

# Historia wykonania przepływów
FLOW_HISTORY = []


def task(
    name: Optional[str] = None,
    description: Optional[str] = None,
    validate_input: Optional[Callable] = None,
    validate_output: Optional[Callable] = None,
):
    """Dekorator do rejestrowania funkcji jako zadania w przepływie."""

    def decorator(func):
        task_name = name or func.__name__
        task_desc = description or func.__doc__ or ""
        REGISTRY[func.__name__] = {
            "name": task_name,
            "description": task_desc,
            "function": func,
            "signature": inspect.signature(func),
            "validate_input": validate_input,
            "validate_output": validate_output,
        }

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            start_time = time.time()
            task_id = f"{func.__name__}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
            logger.info(f"Rozpoczęcie zadania: {task_name}")
            task_info = {
                "task_id": task_id,
                "name": task_name,
                "start_time": datetime.now().isoformat(),
                "status": FlowStatus.RUNNING,
                "args": str(args),
                "kwargs": str(kwargs),
            }

            if validate_input:
                try:
                    validate_input(*args, **kwargs)
                except Exception as e:
                    logger.error(f"Błąd walidacji danych wejściowych: {str(e)}")
                    task_info["status"] = FlowStatus.FAILED
                    task_info["error"] = str(e)
                    task_info["end_time"] = datetime.now().isoformat()
                    task_info["duration"] = time.time() - start_time
                    FLOW_HISTORY.append(task_info)
                    raise ValueError(f"Błąd walidacji danych wejściowych: {str(e)}")

            try:
                result = func(*args, **kwargs)
                if validate_output:
                    try:
                        validate_output(result)
                    except Exception as e:
                        logger.error(f"Błąd walidacji danych wyjściowych: {str(e)}")
                        task_info["status"] = FlowStatus.FAILED
                        task_info["error"] = str(e)
                        task_info["end_time"] = datetime.now().isoformat()
                        task_info["duration"] = time.time() - start_time
                        FLOW_HISTORY.append(task_info)
                        raise ValueError(f"Błąd walidacji danych wyjściowych: {str(e)}")

                task_info["status"] = FlowStatus.COMPLETED
                task_info["end_time"] = datetime.now().isoformat()
                task_info["duration"] = time.time() - start_time
                FLOW_HISTORY.append(task_info)
                logger.info(f"Zakończenie zadania: {task_name} (czas: {task_info['duration']:.2f}s)")
                return result
            except Exception as e:
                logger.error(f"Błąd wykonania zadania: {task_name} - {str(e)}")
                logger.error(traceback.format_exc())
                task_info["status"] = FlowStatus.FAILED
                task_info["error"] = str(e)
                task_info["traceback"] = traceback.format_exc()
                task_info["end_time"] = datetime.now().isoformat()
                task_info["duration"] = time.time() - start_time
                FLOW_HISTORY.append(task_info)
                raise

        return wrapper

    return decorator


def flow(name: Optional[str] = None, description: Optional[str] = None):
    """Dekorator do definiowania przepływu."""

    def decorator(func):
        flow_name = name or func.__name__
        flow_desc = description or func.__doc__ or ""

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            flow_id = f"{flow_name}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
            logger.info(f"Rozpoczęcie przepływu: {flow_name}")
            flow_info = {
                "flow_id": flow_id,
                "name": flow_name,
                "description": flow_desc,
                "start_time": datetime.now().isoformat(),
                "status": FlowStatus.RUNNING,
                "tasks": [],
            }
            try:
                result = func(*args, **kwargs)
                flow_info["status"] = FlowStatus.COMPLETED
                flow_info["end_time"] = datetime.now().isoformat()
                flow_info["result"] = result
                save_flow(flow_info)
                logger.info(f"Zakończenie przepływu: {flow_name}")
                return result
            except Exception as e:
                logger.error(f"Błąd wykonania przepływu: {flow_name} - {str(e)}")
                logger.error(traceback.format_exc())
                flow_info["status"] = FlowStatus.FAILED
                flow_info["error"] = str(e)
                flow_info["traceback"] = traceback.format_exc()
                flow_info["end_time"] = datetime.now().isoformat()
                save_flow(flow_info)
                raise

        return wrapper

    return decorator


def run_flow_from_dsl(dsl_text: str, input_data: Dict[str, Any] = None) -> Dict[str, Any]:
    """Uruchamia przepływ zdefiniowany w DSL."""
    if input_data is None:
        input_data = {}

    flow_structure = parse_dsl(dsl_text)
    flow_name = flow_structure["name"]
    flow_description = flow_structure["description"]
    connections = flow_structure["connections"]

    graph: Dict[str, List[str]] = {}
    all_tasks = set()
    for source, target in connections:
        graph.setdefault(source, []).append(target)
        all_tasks.add(source)
        all_tasks.add(target)

    for task_name in all_tasks:
        if task_name not in REGISTRY:
            raise ValueError(f"Zadanie '{task_name}' nie jest zarejestrowane")

    has_predecessor = {task_name: False for task_name in all_tasks}
    for _source, target in connections:
        has_predecessor[target] = True
    start_tasks = [t for t, has_pred in has_predecessor.items() if not has_pred]

    flow_id = f"{flow_name}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    flow_info = {
        "flow_id": flow_id,
        "name": flow_name,
        "description": flow_description,
        "start_time": datetime.now().isoformat(),
        "status": FlowStatus.RUNNING,
        "tasks": [],
        "connections": connections,
    }
    logger.info(f"Rozpoczęcie przepływu: {flow_name}")

    results: Dict[str, Any] = {}
    task_queue = list(start_tasks)
    completed_tasks = set()

    while task_queue:
        current_task = task_queue.pop(0)
        predecessors = [source for source, target in connections if target == current_task]
        if not all(pred in completed_tasks for pred in predecessors):
            task_queue.append(current_task)
            continue

        if predecessors:
            task_input: Any = {}
            for pred in predecessors:
                if isinstance(results[pred], dict):
                    task_input.update(results[pred])
                else:
                    task_input = results[pred]
        else:
            task_input = input_data

        task_func = REGISTRY[current_task]["function"]
        try:
            sig = inspect.signature(task_func)
            if len(sig.parameters) == 1 and isinstance(task_input, dict):
                task_result = task_func(task_input)
            elif isinstance(task_input, dict):
                task_result = task_func(**task_input)
            else:
                task_result = task_func(task_input)

            results[current_task] = task_result
            completed_tasks.add(current_task)
            for next_task in graph.get(current_task, []):
                if next_task not in completed_tasks and next_task not in task_queue:
                    task_queue.append(next_task)
        except Exception as e:
            logger.error(f"Błąd wykonania zadania {current_task}: {str(e)}")
            logger.error(traceback.format_exc())
            flow_info["status"] = FlowStatus.FAILED
            flow_info["error"] = str(e)
            flow_info["traceback"] = traceback.format_exc()
            flow_info["end_time"] = datetime.now().isoformat()
            save_flow(flow_info)
            raise

    flow_info["status"] = FlowStatus.COMPLETED
    flow_info["end_time"] = datetime.now().isoformat()
    flow_info["results"] = results
    save_flow(flow_info)
    logger.info(f"Zakończenie przepływu: {flow_name}")
    return results


if __name__ == "__main__":

    @task(name="Pobieranie e-maili", description="Pobiera e-maile z serwera IMAP")
    def fetch_emails(server: str, username: str, password: str) -> List[Dict[str, Any]]:
        logger.info(f"Pobieranie e-maili z {server} dla użytkownika {username}")
        time.sleep(1)
        return [
            {"id": "1", "subject": "Ważna wiadomość", "body": "Treść ważnej wiadomości", "urgent": True},
            {"id": "2", "subject": "Zwykła wiadomość", "body": "Treść zwykłej wiadomości", "urgent": False},
        ]

    @task(name="Klasyfikacja e-maili", description="Klasyfikuje e-maile na pilne i zwykłe")
    def classify_emails(emails: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
        logger.info(f"Klasyfikacja {len(emails)} e-maili")
        time.sleep(0.5)
        urgent = [email for email in emails if email.get("urgent", False)]
        regular = [email for email in emails if not email.get("urgent", False)]
        return {"urgent_emails": urgent, "regular_emails": regular}

    @task(name="Przetwarzanie pilnych e-maili", description="Przetwarza pilne e-maile")
    def process_urgent_emails(urgent_emails: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        logger.info(f"Przetwarzanie {len(urgent_emails)} pilnych e-maili")
        time.sleep(0.5)
        return [{"id": email["id"], "response": f"Pilna odpowiedź na: {email['subject']}"} for email in urgent_emails]

    @task(name="Przetwarzanie zwykłych e-maili", description="Przetwarza zwykłe e-maile")
    def process_regular_emails(regular_emails: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        logger.info(f"Przetwarzanie {len(regular_emails)} zwykłych e-maili")
        time.sleep(0.5)
        return [{"id": email["id"], "response": f"Zwykła odpowiedź na: {email['subject']}"} for email in regular_emails]

    dsl_text = """
    flow EmailProcessing:
        description: "Przetwarzanie e-maili"
        fetch_emails -> classify_emails
        classify_emails -> [process_urgent_emails, process_regular_emails]
    """
    save_dsl(dsl_text, "email_processing.dsl")
    results = run_flow_from_dsl(
        dsl_text, {"server": "imap.example.com", "username": "test@example.com", "password": "password123"}
    )
    print("Wyniki przepływu:", results)
    for flow_info in list_flows():
        print(f"Przepływ: {flow_info['name']} (status: {flow_info['status']})")
