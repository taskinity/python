"""
Task Scheduler for Taskinity.

This module provides functionality for scheduling flows to run at specific times
or intervals, with support for various scheduling patterns.
"""
import datetime
import json
import logging
import os
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Dict, List, Any, Optional, Union, Callable, TypeVar

try:
    import schedule
    SCHEDULE_AVAILABLE = True
except ImportError:
    SCHEDULE_AVAILABLE = False


class ScheduleType(Enum):
    """Types of schedules supported by the scheduler."""
    INTERVAL = "interval"  # Run every X minutes
    DAILY = "daily"        # Run at specific time(s) each day
    WEEKLY = "weekly"      # Run on specific day(s) of the week
    MONTHLY = "monthly"    # Run on specific day(s) of the month


class TaskScheduler:
    """Scheduler for Taskinity flows."""
    
    def __init__(
        self,
        storage_dir: str = "schedules",
        logger: Optional[logging.Logger] = None
    ):
        """
        Initialize the task scheduler.
        
        Args:
            storage_dir: Directory to store schedule definitions
            logger: Logger instance (optional)
        """
        if not SCHEDULE_AVAILABLE:
            raise ImportError("Schedule package is required for task scheduling. "
                             "Install with: pip install schedule")
        
        self.logger = logger or logging.getLogger(__name__)
        self.storage_dir = storage_dir
        self.schedules = {}
        self.running = False
        self.thread = None
        
        # Create storage directory if it doesn't exist
        os.makedirs(storage_dir, exist_ok=True)
        
        # Load existing schedules
        self._load_schedules()
    
    def _load_schedules(self) -> None:
        """Load existing schedules from storage directory."""
        self.logger.info(f"Loading schedules from {self.storage_dir}")
        
        schedule_files = Path(self.storage_dir).glob("*.json")
        for file_path in schedule_files:
            try:
                with open(file_path, "r") as f:
                    schedule_data = json.load(f)
                
                schedule_id = file_path.stem
                self.schedules[schedule_id] = schedule_data
                self.logger.info(f"Loaded schedule {schedule_id}")
            
            except Exception as e:
                self.logger.error(f"Error loading schedule from {file_path}: {str(e)}")
    
    def _save_schedule(self, schedule_id: str, schedule_data: Dict[str, Any]) -> None:
        """
        Save schedule to storage directory.
        
        Args:
            schedule_id: Schedule ID
            schedule_data: Schedule data
        """
        file_path = Path(self.storage_dir) / f"{schedule_id}.json"
        
        try:
            with open(file_path, "w") as f:
                json.dump(schedule_data, f, indent=2)
            
            self.logger.info(f"Saved schedule {schedule_id}")
        
        except Exception as e:
            self.logger.error(f"Error saving schedule {schedule_id}: {str(e)}")
    
    def _delete_schedule_file(self, schedule_id: str) -> None:
        """
        Delete schedule file from storage directory.
        
        Args:
            schedule_id: Schedule ID
        """
        file_path = Path(self.storage_dir) / f"{schedule_id}.json"
        
        try:
            if file_path.exists():
                file_path.unlink()
                self.logger.info(f"Deleted schedule file for {schedule_id}")
        
        except Exception as e:
            self.logger.error(f"Error deleting schedule file for {schedule_id}: {str(e)}")
    
    def create_schedule(
        self,
        flow_path: str,
        schedule_type: ScheduleType,
        schedule_params: Dict[str, Any],
        input_data: Optional[Dict[str, Any]] = None,
        name: Optional[str] = None,
        description: Optional[str] = None
    ) -> str:
        """
        Create a new schedule.
        
        Args:
            flow_path: Path to the flow DSL file
            schedule_type: Type of schedule
            schedule_params: Parameters for the schedule type
            input_data: Input data for the flow (optional)
            name: Schedule name (optional)
            description: Schedule description (optional)
            
        Returns:
            Schedule ID
        """
        # Validate flow path
        if not os.path.exists(flow_path):
            raise ValueError(f"Flow file not found: {flow_path}")
        
        # Generate schedule ID
        schedule_id = f"schedule_{int(time.time())}_{os.path.basename(flow_path)}"
        
        # Create schedule data
        schedule_data = {
            "flow_path": flow_path,
            "schedule_type": schedule_type.value,
            "schedule_params": schedule_params,
            "input_data": input_data or {},
            "name": name or os.path.basename(flow_path),
            "description": description or f"Schedule for {os.path.basename(flow_path)}",
            "created_at": datetime.datetime.now().isoformat(),
            "updated_at": datetime.datetime.now().isoformat(),
            "last_run": None,
            "next_run": None,
            "enabled": True
        }
        
        # Save schedule
        self.schedules[schedule_id] = schedule_data
        self._save_schedule(schedule_id, schedule_data)
        
        # Register schedule if scheduler is running
        if self.running:
            self._register_schedule(schedule_id, schedule_data)
        
        self.logger.info(f"Created schedule {schedule_id}")
        return schedule_id
    
    def update_schedule(
        self,
        schedule_id: str,
        schedule_type: Optional[ScheduleType] = None,
        schedule_params: Optional[Dict[str, Any]] = None,
        input_data: Optional[Dict[str, Any]] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        enabled: Optional[bool] = None
    ) -> None:
        """
        Update an existing schedule.
        
        Args:
            schedule_id: Schedule ID
            schedule_type: Type of schedule (optional)
            schedule_params: Parameters for the schedule type (optional)
            input_data: Input data for the flow (optional)
            name: Schedule name (optional)
            description: Schedule description (optional)
            enabled: Whether the schedule is enabled (optional)
        """
        if schedule_id not in self.schedules:
            raise ValueError(f"Schedule not found: {schedule_id}")
        
        schedule_data = self.schedules[schedule_id]
        
        # Update schedule data
        if schedule_type is not None:
            schedule_data["schedule_type"] = schedule_type.value
        
        if schedule_params is not None:
            schedule_data["schedule_params"] = schedule_params
        
        if input_data is not None:
            schedule_data["input_data"] = input_data
        
        if name is not None:
            schedule_data["name"] = name
        
        if description is not None:
            schedule_data["description"] = description
        
        if enabled is not None:
            schedule_data["enabled"] = enabled
        
        schedule_data["updated_at"] = datetime.datetime.now().isoformat()
        
        # Save schedule
        self._save_schedule(schedule_id, schedule_data)
        
        # Re-register schedule if scheduler is running
        if self.running:
            # Clear existing schedule
            schedule.clear(schedule_id)
            
            # Register schedule if enabled
            if schedule_data.get("enabled", True):
                self._register_schedule(schedule_id, schedule_data)
        
        self.logger.info(f"Updated schedule {schedule_id}")
    
    def delete_schedule(self, schedule_id: str) -> None:
        """
        Delete a schedule.
        
        Args:
            schedule_id: Schedule ID
        """
        if schedule_id not in self.schedules:
            raise ValueError(f"Schedule not found: {schedule_id}")
        
        # Clear schedule if scheduler is running
        if self.running:
            schedule.clear(schedule_id)
        
        # Delete schedule
        del self.schedules[schedule_id]
        self._delete_schedule_file(schedule_id)
        
        self.logger.info(f"Deleted schedule {schedule_id}")
    
    def get_schedule(self, schedule_id: str) -> Dict[str, Any]:
        """
        Get schedule data.
        
        Args:
            schedule_id: Schedule ID
            
        Returns:
            Schedule data
        """
        if schedule_id not in self.schedules:
            raise ValueError(f"Schedule not found: {schedule_id}")
        
        return self.schedules[schedule_id]
    
    def list_schedules(self) -> List[Dict[str, Any]]:
        """
        List all schedules.
        
        Returns:
            List of schedules
        """
        return [
            {"id": schedule_id, **schedule_data}
            for schedule_id, schedule_data in self.schedules.items()
        ]
    
    def run_schedule(self, schedule_id: str) -> Any:
        """
        Run a schedule immediately.
        
        Args:
            schedule_id: Schedule ID
            
        Returns:
            Result of the flow execution
        """
        if schedule_id not in self.schedules:
            raise ValueError(f"Schedule not found: {schedule_id}")
        
        schedule_data = self.schedules[schedule_id]
        
        # Import here to avoid circular imports
        from taskinity import run_flow_from_dsl, load_dsl
        
        # Load flow DSL
        flow_path = schedule_data["flow_path"]
        flow_dsl = load_dsl(flow_path)
        
        # Run flow
        self.logger.info(f"Running schedule {schedule_id}")
        
        try:
            result = run_flow_from_dsl(flow_dsl, schedule_data["input_data"])
            
            # Update last run time
            schedule_data["last_run"] = datetime.datetime.now().isoformat()
            self._save_schedule(schedule_id, schedule_data)
            
            return result
        
        except Exception as e:
            self.logger.error(f"Error running schedule {schedule_id}: {str(e)}")
            raise
    
    def start(self) -> None:
        """Start the scheduler."""
        if self.running:
            self.logger.warning("Scheduler is already running")
            return
        
        self.logger.info("Starting scheduler")
        
        # Register all enabled schedules
        for schedule_id, schedule_data in self.schedules.items():
            if schedule_data.get("enabled", True):
                self._register_schedule(schedule_id, schedule_data)
        
        # Start scheduler in a separate thread
        self.running = True
        self.thread = threading.Thread(target=self._run_scheduler)
        self.thread.daemon = True
        self.thread.start()
    
    def stop(self) -> None:
        """Stop the scheduler."""
        if not self.running:
            self.logger.warning("Scheduler is not running")
            return
        
        self.logger.info("Stopping scheduler")
        
        # Clear all schedules
        schedule.clear()
        
        # Stop scheduler
        self.running = False
        
        # Wait for thread to finish
        if self.thread:
            self.thread.join(timeout=1)
            self.thread = None
    
    def _run_scheduler(self) -> None:
        """Run the scheduler loop."""
        while self.running:
            schedule.run_pending()
            time.sleep(1)
    
    def _register_schedule(self, schedule_id: str, schedule_data: Dict[str, Any]) -> None:
        """
        Register a schedule with the scheduler.
        
        Args:
            schedule_id: Schedule ID
            schedule_data: Schedule data
        """
        schedule_type = schedule_data["schedule_type"]
        schedule_params = schedule_data["schedule_params"]
        
        # Create job function
        def job():
            try:
                self.run_schedule(schedule_id)
            except Exception as e:
                self.logger.error(f"Error running schedule {schedule_id}: {str(e)}")
        
        # Register job based on schedule type
        if schedule_type == ScheduleType.INTERVAL.value:
            minutes = schedule_params.get("minutes", 60)
            job_schedule = schedule.every(minutes).minutes
            job_schedule.do(job).tag(schedule_id)
            
            # Calculate next run time
            next_run = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
            schedule_data["next_run"] = next_run.isoformat()
        
        elif schedule_type == ScheduleType.DAILY.value:
            time_str = schedule_params.get("time", "00:00")
            job_schedule = schedule.every().day.at(time_str)
            job_schedule.do(job).tag(schedule_id)
            
            # Calculate next run time
            hour, minute = map(int, time_str.split(":"))
            next_run = datetime.datetime.now().replace(hour=hour, minute=minute)
            if next_run < datetime.datetime.now():
                next_run += datetime.timedelta(days=1)
            schedule_data["next_run"] = next_run.isoformat()
        
        elif schedule_type == ScheduleType.WEEKLY.value:
            day = schedule_params.get("day", "monday")
            time_str = schedule_params.get("time", "00:00")
            
            # Get day of week method
            day_method = getattr(schedule.every(), day.lower())
            job_schedule = day_method.at(time_str)
            job_schedule.do(job).tag(schedule_id)
            
            # Calculate next run time
            hour, minute = map(int, time_str.split(":"))
            weekday = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                      "friday": 4, "saturday": 5, "sunday": 6}[day.lower()]
            
            next_run = datetime.datetime.now().replace(hour=hour, minute=minute)
            days_ahead = weekday - next_run.weekday()
            if days_ahead <= 0:  # Target day already happened this week
                days_ahead += 7
            next_run += datetime.timedelta(days=days_ahead)
            schedule_data["next_run"] = next_run.isoformat()
        
        elif schedule_type == ScheduleType.MONTHLY.value:
            day = schedule_params.get("day", 1)
            time_str = schedule_params.get("time", "00:00")
            
            # Register job using a custom function
            def monthly_job():
                now = datetime.datetime.now()
                target_day = day
                
                # Adjust for months with fewer days
                month_days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
                if now.month == 2 and now.year % 4 == 0 and (now.year % 100 != 0 or now.year % 400 == 0):
                    month_days[1] = 29
                
                if target_day > month_days[now.month - 1]:
                    target_day = month_days[now.month - 1]
                
                target_date = now.replace(day=target_day)
                hour, minute = map(int, time_str.split(":"))
                target_time = target_date.replace(hour=hour, minute=minute)
                
                if target_time > now:
                    # Run today
                    seconds_until = (target_time - now).total_seconds()
                    threading.Timer(seconds_until, job).start()
                else:
                    # Run next month
                    next_month = now.month + 1
                    next_year = now.year
                    if next_month > 12:
                        next_month = 1
                        next_year += 1
                    
                    # Adjust for months with fewer days
                    target_day = day
                    if target_day > month_days[next_month - 1]:
                        target_day = month_days[next_month - 1]
                    
                    next_run = datetime.datetime(next_year, next_month, target_day, hour, minute)
                    seconds_until = (next_run - now).total_seconds()
                    threading.Timer(seconds_until, job).start()
                    
                    # Update next run time in schedule data
                    schedule_data["next_run"] = next_run.isoformat()
                    self._save_schedule(schedule_id, schedule_data)
            
            # Run monthly job
            monthly_job()
        
        else:
            self.logger.error(f"Unknown schedule type: {schedule_type}")
        
        # Save updated schedule data
        self._save_schedule(schedule_id, schedule_data)


from .scheduler_cli import ScheduleManager, main  # noqa: E402,F401

if __name__ == "__main__":
    main()
