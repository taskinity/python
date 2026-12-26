"""
Taskinity - Intelligent Task Orchestration Framework.

Provides:
- PersonAuth (RFC 8628), Lockerless credential leases, and 18 Git + operational ticketing connectors
- Canonical [domain]/[org]/[project] layout for operational (non-Git) & Git Planfile projects
- OQLLM process orchestration, interactive CLI shell, MCP stdio server, loopback REST API & Wellman URI adapter
- Legacy Flow DSL decorators, visualization, scheduling, and parallel execution (when optional extras are installed)
"""

__version__ = "0.4.0"

# Zero-dependency platform modules
from taskinity.layout import (  # noqa: F401
    ProjectCoordinate,
    init_project,
    parse_coordinate,
    plan_migrate_legacy,
    scan_workspace,
    workspace_path,
)
from taskinity.oqllm_bridge import OQLLMClient, orchestrate_queue, plan_ticket_process  # noqa: F401
from taskinity.personauth import PersonAuthDeviceClient, PersonAuthError  # noqa: F401
from taskinity.platforms import PLATFORMS, list_platforms  # noqa: F401
from taskinity.remote import RemoteAPIError, RemoteWriteUnsupported, TaskinityRemoteClient  # noqa: F401
from taskinity.remote_sync import SyncError, sync_remote  # noqa: F401

# Optional legacy Flow DSL functionality (may require pandas/schedule/loguru/requests)
try:
    from taskinity.core.taskinity_core import (  # noqa: F401
        REGISTRY,
        FlowStatus,
        flow,
        parse_dsl,
        run_flow_from_dsl,
        task,
    )
    from taskinity.parallel_executor import ParallelFlowExecutor, run_parallel_flow_from_dsl  # noqa: F401
except ImportError:
    pass

try:
    from taskinity.execution_visualizer import generate_execution_report, visualize_execution  # noqa: F401
    from taskinity.flow_visualizer import (  # noqa: F401
        generate_ascii_diagram,
        generate_mermaid_from_dsl,
        visualize_flow,
    )
except ImportError:
    pass

try:
    from taskinity.flow_scheduler import (  # noqa: F401
        FlowSchedule,
        FlowScheduler,
        create_schedule,
        delete_schedule,
        list_schedules,
        start_scheduler,
        stop_scheduler,
    )
except ImportError:
    pass

try:
    from taskinity.notification_service import (  # noqa: F401
        configure_notifications,
        notify_flow_status,
        test_notification,
    )
except ImportError:
    pass

try:
    from taskinity.data_processors import CSVProcessor, DatabaseProcessor, DataProcessor, JSONProcessor  # noqa: F401
    from taskinity.data_transformers import (  # noqa: F401
        DataTransformer,
        FilterTransformer,
        MapTransformer,
        ReduceTransformer,
    )
except ImportError:
    pass

try:
    from taskinity.api_client import APIClient, GraphQLClient, RESTClient, WebSocketClient  # noqa: F401
except (ImportError, NameError):
    pass

try:
    from taskinity.api import TaskinityAPI, expose_flow, run_api_server, unexpose_flow  # noqa: F401
except ImportError:
    pass

try:
    from taskinity.dashboard import run_dashboard  # noqa: F401
except ImportError:
    pass

try:
    from taskinity.examples import (  # noqa: F401
        create_examples_directory,
        create_templates_directory,
        list_examples,
        list_templates,
    )
    from taskinity.utils import (  # noqa: F401
        cache_result,
        retry,
        setup_logger,
        timed_execution,
        validate_json,
        validate_schema,
    )
except ImportError:
    pass

try:
    from taskinity.extensions.mermaid_converter import convert_to_mermaid, export_as_png, export_as_svg  # noqa: F401
except ImportError:
    pass

try:
    from taskinity.extensions.code_converter import analyze_code_structure, convert_code_to_taskinity  # noqa: F401
except ImportError:
    pass

__all__ = [
    "__version__",
    "PLATFORMS",
    "list_platforms",
    "ProjectCoordinate",
    "parse_coordinate",
    "workspace_path",
    "init_project",
    "scan_workspace",
    "plan_migrate_legacy",
    "PersonAuthDeviceClient",
    "PersonAuthError",
    "OQLLMClient",
    "plan_ticket_process",
    "orchestrate_queue",
]
