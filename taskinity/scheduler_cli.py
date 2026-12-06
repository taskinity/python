"""CLI manager and entrypoint for Taskinity TaskScheduler."""
import argparse
import os
from pathlib import Path
from typing import Optional

from .scheduler import ScheduleType, TaskScheduler

class ScheduleManager:
    """Command-line interface for managing schedules."""
    
    def __init__(self, storage_dir: str = "schedules"):
        """
        Initialize the schedule manager.
        
        Args:
            storage_dir: Directory to store schedule definitions
        """
        self.scheduler = TaskScheduler(storage_dir=storage_dir)
    
    def start(self) -> None:
        """Start the scheduler."""
        self.scheduler.start()
        print("Scheduler started")
    
    def stop(self) -> None:
        """Stop the scheduler."""
        self.scheduler.stop()
        print("Scheduler stopped")
    
    def create(
        self,
        flow_path: str,
        interval: Optional[int] = None,
        daily_time: Optional[str] = None,
        weekly_day: Optional[str] = None,
        weekly_time: Optional[str] = None,
        monthly_day: Optional[int] = None,
        monthly_time: Optional[str] = None,
        name: Optional[str] = None,
        description: Optional[str] = None
    ) -> None:
        """
        Create a new schedule.
        
        Args:
            flow_path: Path to the flow DSL file
            interval: Run every X minutes (for interval schedule)
            daily_time: Time to run (for daily schedule, format: HH:MM)
            weekly_day: Day of week (for weekly schedule)
            weekly_time: Time to run (for weekly schedule, format: HH:MM)
            monthly_day: Day of month (for monthly schedule)
            monthly_time: Time to run (for monthly schedule, format: HH:MM)
            name: Schedule name (optional)
            description: Schedule description (optional)
        """
        # Determine schedule type and parameters
        if interval is not None:
            schedule_type = ScheduleType.INTERVAL
            schedule_params = {"minutes": interval}
        elif daily_time is not None:
            schedule_type = ScheduleType.DAILY
            schedule_params = {"time": daily_time}
        elif weekly_day is not None:
            schedule_type = ScheduleType.WEEKLY
            schedule_params = {"day": weekly_day, "time": weekly_time or "00:00"}
        elif monthly_day is not None:
            schedule_type = ScheduleType.MONTHLY
            schedule_params = {"day": monthly_day, "time": monthly_time or "00:00"}
        else:
            print("Error: No schedule parameters provided")
            return
        
        # Create schedule
        try:
            schedule_id = self.scheduler.create_schedule(
                flow_path=flow_path,
                schedule_type=schedule_type,
                schedule_params=schedule_params,
                name=name,
                description=description
            )
            print(f"Created schedule: {schedule_id}")
        
        except Exception as e:
            print(f"Error creating schedule: {str(e)}")
    
    def list(self) -> None:
        """List all schedules."""
        schedules = self.scheduler.list_schedules()
        
        if not schedules:
            print("No schedules found")
            return
        
        print(f"Found {len(schedules)} schedules:")
        for schedule in schedules:
            enabled = "Enabled" if schedule.get("enabled", True) else "Disabled"
            print(f"- {schedule['id']} ({enabled}): {schedule['name']}")
            print(f"  Flow: {schedule['flow_path']}")
            print(f"  Type: {schedule['schedule_type']}")
            print(f"  Last run: {schedule.get('last_run', 'Never')}")
            print(f"  Next run: {schedule.get('next_run', 'Not scheduled')}")
            print()
    
    def run(self, schedule_id: str) -> None:
        """
        Run a schedule immediately.
        
        Args:
            schedule_id: Schedule ID
        """
        try:
            self.scheduler.run_schedule(schedule_id)
            print(f"Schedule {schedule_id} executed successfully")
        
        except Exception as e:
            print(f"Error running schedule: {str(e)}")
    
    def delete(self, schedule_id: str) -> None:
        """
        Delete a schedule.
        
        Args:
            schedule_id: Schedule ID
        """
        try:
            self.scheduler.delete_schedule(schedule_id)
            print(f"Deleted schedule: {schedule_id}")
        
        except Exception as e:
            print(f"Error deleting schedule: {str(e)}")
    
    def enable(self, schedule_id: str) -> None:
        """
        Enable a schedule.
        
        Args:
            schedule_id: Schedule ID
        """
        try:
            self.scheduler.update_schedule(schedule_id, enabled=True)
            print(f"Enabled schedule: {schedule_id}")
        
        except Exception as e:
            print(f"Error enabling schedule: {str(e)}")
    
    def disable(self, schedule_id: str) -> None:
        """
        Disable a schedule.
        
        Args:
            schedule_id: Schedule ID
        """
        try:
            self.scheduler.update_schedule(schedule_id, enabled=False)
            print(f"Disabled schedule: {schedule_id}")
        
        except Exception as e:
            print(f"Error disabling schedule: {str(e)}")


def main():
    """Command-line entry point."""
    import argparse
    
    parser = argparse.ArgumentParser(description="Taskinity Schedule Manager")
    subparsers = parser.add_subparsers(dest="command", help="Command to run")
    
    # Start scheduler
    start_parser = subparsers.add_parser("start", help="Start the scheduler")
    
    # Stop scheduler
    stop_parser = subparsers.add_parser("stop", help="Stop the scheduler")
    
    # Create schedule
    create_parser = subparsers.add_parser("create", help="Create a new schedule")
    create_parser.add_argument("flow_path", help="Path to the flow DSL file")
    create_parser.add_argument("--interval", type=int, help="Run every X minutes")
    create_parser.add_argument("--daily-time", help="Time to run (format: HH:MM)")
    create_parser.add_argument("--weekly-day", help="Day of week")
    create_parser.add_argument("--weekly-time", help="Time to run (format: HH:MM)")
    create_parser.add_argument("--monthly-day", type=int, help="Day of month")
    create_parser.add_argument("--monthly-time", help="Time to run (format: HH:MM)")
    create_parser.add_argument("--name", help="Schedule name")
    create_parser.add_argument("--description", help="Schedule description")
    
    # List schedules
    list_parser = subparsers.add_parser("list", help="List all schedules")
    
    # Run schedule
    run_parser = subparsers.add_parser("run", help="Run a schedule immediately")
    run_parser.add_argument("schedule_id", help="Schedule ID")
    
    # Delete schedule
    delete_parser = subparsers.add_parser("delete", help="Delete a schedule")
    delete_parser.add_argument("schedule_id", help="Schedule ID")
    
    # Enable schedule
    enable_parser = subparsers.add_parser("enable", help="Enable a schedule")
    enable_parser.add_argument("schedule_id", help="Schedule ID")
    
    # Disable schedule
    disable_parser = subparsers.add_parser("disable", help="Disable a schedule")
    disable_parser.add_argument("schedule_id", help="Schedule ID")
    
    # Parse arguments
    args = parser.parse_args()
    
    # Create schedule manager
    manager = ScheduleManager()
    
    # Run command
    if args.command == "start":
        manager.start()
    elif args.command == "stop":
        manager.stop()
    elif args.command == "create":
        manager.create(
            flow_path=args.flow_path,
            interval=args.interval,
            daily_time=args.daily_time,
            weekly_day=args.weekly_day,
            weekly_time=args.weekly_time,
            monthly_day=args.monthly_day,
            monthly_time=args.monthly_time,
            name=args.name,
            description=args.description
        )
    elif args.command == "list":
        manager.list()
    elif args.command == "run":
        manager.run(args.schedule_id)
    elif args.command == "delete":
        manager.delete(args.schedule_id)
    elif args.command == "enable":
        manager.enable(args.schedule_id)
    elif args.command == "disable":
        manager.disable(args.schedule_id)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
