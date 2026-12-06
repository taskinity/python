#!/usr/bin/env python3
"""
Moduł do planowania wykonania przepływów w Taskinity.
Umożliwia zaplanowanie wykonania przepływów w określonych terminach.
"""
import os
import json
import time
import logging
import threading
import schedule
from pathlib import Path
from typing import Dict, List, Any, Optional, Union
from datetime import datetime, timedelta

# Import funkcji z Taskinity
from taskinity.core.taskinity_core import run_flow_from_dsl, parse_dsl
from taskinity.flow_dsl import load_dsl

# Opcjonalny import równoległego wykonawcy
try:
    from taskinity.parallel_executor import run_parallel_flow_from_dsl
    PARALLEL_AVAILABLE = True
except ImportError:
    PARALLEL_AVAILABLE = False

# Opcjonalny import powiadomień
try:
    from taskinity.notification_service import notify_flow_status
    NOTIFICATIONS_AVAILABLE = True
except ImportError:
    NOTIFICATIONS_AVAILABLE = False

# Konfiguracja loggera
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("taskinity.flow_scheduler")

# Ścieżki do katalogów
BASE_DIR = Path(__file__).parent.parent
SCHEDULE_DIR = BASE_DIR / "schedules"
DSL_DIR = BASE_DIR / "dsl_definitions"

# Upewniamy się, że katalogi istnieją
os.makedirs(SCHEDULE_DIR, exist_ok=True)
os.makedirs(DSL_DIR, exist_ok=True)

# Globalna flaga do kontroli wątku planowania
scheduler_running = False
scheduler_thread = None


def _save_schedule(schedule_obj: "FlowSchedule") -> None:
    """Late-import save_schedule to avoid circular dependency while preserving monkeypatching."""
    from taskinity.flow_scheduler import save_schedule

    save_schedule(schedule_obj)


class FlowSchedule:
    """Klasa reprezentująca zaplanowane wykonanie przepływu."""
    def __init__(self, 
                 schedule_id: str,
                 dsl_path: str,
                 input_data: Optional[Dict[str, Any]] = None,
                 schedule_type: str = "interval",
                 interval_minutes: int = 60,
                 cron_expression: Optional[str] = None,
                 next_run: Optional[datetime] = None,
                 enabled: bool = True,
                 use_parallel: bool = False,
                 description: Optional[str] = None):
        """
        Inicjalizuje zaplanowane wykonanie przepływu.
        
        Args:
            schedule_id: Unikalny identyfikator harmonogramu
            dsl_path: Ścieżka do pliku DSL lub nazwa pliku w katalogu DSL_DIR
            input_data: Dane wejściowe dla przepływu
            schedule_type: Typ harmonogramu ('interval', 'daily', 'weekly', 'monthly', 'cron')
            interval_minutes: Interwał w minutach (dla typu 'interval')
            cron_expression: Wyrażenie cron (dla typu 'cron')
            next_run: Następne zaplanowane wykonanie
            enabled: Czy harmonogram jest aktywny
            use_parallel: Czy używać równoległego wykonania
            description: Opis harmonogramu
        """
        self.schedule_id = schedule_id
        self.dsl_path = dsl_path
        self.input_data = input_data or {}
        self.schedule_type = schedule_type
        self.interval_minutes = interval_minutes
        self.cron_expression = cron_expression
        self.next_run = next_run
        self.enabled = enabled
        self.use_parallel = use_parallel and PARALLEL_AVAILABLE
        self.description = description
        self.last_run = None
        self.last_status = None
        self.job = None  # Referencja do zadania w bibliotece schedule
    
    def to_dict(self) -> Dict[str, Any]:
        """Konwertuje obiekt do słownika."""
        return {
            "schedule_id": self.schedule_id,
            "dsl_path": self.dsl_path,
            "input_data": self.input_data,
            "schedule_type": self.schedule_type,
            "interval_minutes": self.interval_minutes,
            "cron_expression": self.cron_expression,
            "next_run": self.next_run.isoformat() if self.next_run else None,
            "enabled": self.enabled,
            "use_parallel": self.use_parallel,
            "description": self.description,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "last_status": self.last_status
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'FlowSchedule':
        """Tworzy obiekt z słownika."""
        # Konwersja dat z formatu ISO
        next_run = None
        if data.get("next_run"):
            try:
                next_run = datetime.fromisoformat(data["next_run"])
            except ValueError:
                pass
        
        last_run = None
        if data.get("last_run"):
            try:
                last_run = datetime.fromisoformat(data["last_run"])
            except ValueError:
                pass
        
        # Tworzenie obiektu
        schedule = cls(
            schedule_id=data["schedule_id"],
            dsl_path=data["dsl_path"],
            input_data=data.get("input_data", {}),
            schedule_type=data.get("schedule_type", "interval"),
            interval_minutes=data.get("interval_minutes", 60),
            cron_expression=data.get("cron_expression"),
            next_run=next_run,
            enabled=data.get("enabled", True),
            use_parallel=data.get("use_parallel", False),
            description=data.get("description")
        )
        
        schedule.last_run = last_run
        schedule.last_status = data.get("last_status")
        
        return schedule
    
    def calculate_next_run(self) -> datetime:
        """Oblicza następny czas wykonania."""
        now = datetime.now()
        
        if self.schedule_type == "interval":
            self.next_run = now + timedelta(minutes=self.interval_minutes)
        
        elif self.schedule_type == "daily":
            # Format: "HH:MM"
            if isinstance(self.cron_expression, str) and ":" in self.cron_expression:
                hour, minute = map(int, self.cron_expression.split(":", 1))
                next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)
                self.next_run = next_run
        
        elif self.schedule_type == "weekly":
            # TODO: Implementacja harmonogramu tygodniowego
            self.next_run = now + timedelta(days=7)
        
        elif self.schedule_type == "monthly":
            # TODO: Implementacja harmonogramu miesięcznego
            self.next_run = now + timedelta(days=30)
        
        else:
            # Domyślnie: interwał 60 minut
            self.next_run = now + timedelta(minutes=60)
        
        return self.next_run
    
    def run(self) -> Dict[str, Any]:
        """Wykonuje zaplanowany przepływ."""
        self.last_run = datetime.now()
        
        try:
            logger.info(f"Uruchamianie przepływu: {self.schedule_id}")
            
            # Ładowanie DSL
            if os.path.isabs(self.dsl_path) and os.path.exists(self.dsl_path):
                dsl_file = self.dsl_path
            else:
                dsl_file = DSL_DIR / self.dsl_path
                if not os.path.exists(dsl_file):
                    raise FileNotFoundError(f"Nie znaleziono pliku DSL: {self.dsl_path}")
            
            dsl_content = load_dsl(str(dsl_file))
            
            # Przygotowanie danych wejściowych
            input_data = self.input_data.copy()
            
            # Dodanie informacji o harmonogramie
            input_data["_schedule"] = {
                "id": self.schedule_id,
                "type": self.schedule_type,
                "run_time": self.last_run.isoformat()
            }
            
            # Wykonanie przepływu
            if self.use_parallel and PARALLEL_AVAILABLE:
                logger.info(f"Uruchamianie przepływu {self.schedule_id} w trybie równoległym")
                result = run_parallel_flow_from_dsl(dsl_content, input_data)
            else:
                logger.info(f"Uruchamianie przepływu {self.schedule_id} w trybie sekwencyjnym")
                result = run_flow_from_dsl(dsl_content, input_data)
            
            # Aktualizacja statusu
            self.last_status = "SUCCESS"
            
            # Wysłanie powiadomienia
            if NOTIFICATIONS_AVAILABLE:
                notify_flow_status(
                    flow_id=self.schedule_id,
                    status="SUCCESS",
                    message=f"Przepływ {self.schedule_id} zakończony pomyślnie",
                    details={
                        "schedule_id": self.schedule_id,
                        "dsl_path": self.dsl_path,
                        "run_time": self.last_run.isoformat(),
                        "result": result
                    }
                )
            
            # Obliczenie następnego wykonania
            self.calculate_next_run()
            
            # Zapisanie zaktualizowanego harmonogramu
            _save_schedule(self)
            
            return {
                "status": "SUCCESS",
                "schedule_id": self.schedule_id,
                "run_time": self.last_run.isoformat(),
                "next_run": self.next_run.isoformat() if self.next_run else None,
                "result": result
            }
        
        except Exception as e:
            logger.error(f"Błąd wykonania przepływu {self.schedule_id}: {str(e)}")
            
            # Aktualizacja statusu
            self.last_status = "ERROR"
            
            # Wysłanie powiadomienia
            if NOTIFICATIONS_AVAILABLE:
                notify_flow_status(
                    flow_id=self.schedule_id,
                    status="ERROR",
                    message=f"Błąd wykonania przepływu {self.schedule_id}: {str(e)}",
                    details={
                        "schedule_id": self.schedule_id,
                        "dsl_path": self.dsl_path,
                        "run_time": self.last_run.isoformat(),
                        "error": str(e)
                    }
                )
            
            # Obliczenie następnego wykonania
            self.calculate_next_run()
            
            # Zapisanie zaktualizowanego harmonogramu
            _save_schedule(self)
            
            return {
                "status": "ERROR",
                "schedule_id": self.schedule_id,
                "run_time": self.last_run.isoformat(),
                "next_run": self.next_run.isoformat() if self.next_run else None,
                "error": str(e)
            }


