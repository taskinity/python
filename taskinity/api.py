#!/usr/bin/env python3
"""
Moduł do integracji Taskinity z API.
Umożliwia udostępnianie przepływów jako endpointów API.
"""

import json
from typing import Any, Dict, List, Optional

try:
    from fastapi import Body, Depends, FastAPI, HTTPException
    from fastapi import Path as PathParam
    from fastapi import Query
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, Field

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False

    class BaseModel:
        pass

    class Field:
        def __init__(self, *args, **kwargs):
            pass


from taskinity.api_config import (  # noqa: E402, F401
    API_CONFIG_FILE,
    BASE_DIR,
    DEFAULT_API_CONFIG,
    DSL_DIR,
    execute_flow_api,
    expose_flow,
    get_flow_definition,
    list_exposed_flows,
    load_api_config,
    logger,
    save_api_config,
    unexpose_flow,
)

if FASTAPI_AVAILABLE:

    class FlowInput(BaseModel):
        """Model danych wejściowych dla przepływu."""

        flow_id: Optional[str] = Field(None, description="Identyfikator przepływu")
        inputs: Dict[str, Any] = Field(default_factory=dict, description="Dane wejściowe dla przepływu")

    class FlowOutput(BaseModel):
        """Model danych wyjściowych dla przepływu."""

        flow_id: str = Field(..., description="Identyfikator przepływu")
        status: str = Field(..., description="Status wykonania przepływu")
        result: Dict[str, Any] = Field(..., description="Wynik wykonania przepływu")
        execution_time: float = Field(..., description="Czas wykonania przepływu (w sekundach)")
        timestamp: str = Field(..., description="Czas zakończenia przepływu")

    class FlowDefinition(BaseModel):
        """Model definicji przepływu."""

        flow_id: str = Field(..., description="Identyfikator przepływu")
        name: str = Field(..., description="Nazwa przepływu")
        description: Optional[str] = Field(None, description="Opis przepływu")
        tasks: List[str] = Field(..., description="Lista zadań w przepływwie")
        connections: List[List[str]] = Field(..., description="Lista połączeń między zadaniami")

    class APIConfig(BaseModel):
        """Model konfiguracji API."""

        host: str = Field("0.0.0.0", description="Host API")
        port: int = Field(8000, description="Port API")
        debug: bool = Field(False, description="Tryb debugowania")
        allowed_origins: List[str] = Field(["*"], description="Dozwolone źródła CORS")
        api_prefix: str = Field("/api/v1", description="Prefiks API")
        require_auth: bool = Field(False, description="Czy wymagać uwierzytelniania")
        auth_token: str = Field("", description="Token uwierzytelniania")
        exposed_flows: List[str] = Field([], description="Lista udostępnionych przepływów")


def create_api_app() -> Any:
    """Tworzy aplikację API."""
    if not FASTAPI_AVAILABLE:
        logger.error("FastAPI nie jest zainstalowane. Zainstaluj pakiet fastapi, aby korzystać z API.")
        return None

    config = load_api_config()
    app = FastAPI(title="Taskinity API", description="API do zarządzania przepływami Taskinity", version="1.0.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config["allowed_origins"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    async def verify_token(authorization: str = Query(None)):
        if not config["require_auth"]:
            return True
        if not authorization:
            raise HTTPException(status_code=401, detail="Brak tokenu uwierzytelniania")
        if authorization.replace("Bearer ", "") != config["auth_token"]:
            raise HTTPException(status_code=401, detail="Nieprawidłowy token uwierzytelniania")
        return True

    @app.post(f"{config['api_prefix']}/flows/{{flow_id}}/execute", response_model=FlowOutput)
    async def execute_flow(
        flow_id: str = PathParam(..., description="Identyfikator przepływu"),
        flow_input: FlowInput = Body(..., description="Dane wejściowe dla przepływu"),
        _: bool = Depends(verify_token),
    ):
        if flow_id not in config["exposed_flows"]:
            raise HTTPException(status_code=404, detail=f"Przepływ {flow_id} nie jest udostępniony")
        result = execute_flow_api(flow_id, flow_input.inputs)
        if result["status"] == "ERROR":
            return JSONResponse(status_code=500, content=result)
        return result

    @app.get(f"{config['api_prefix']}/flows/{{flow_id}}", response_model=FlowDefinition)
    async def get_flow(
        flow_id: str = PathParam(..., description="Identyfikator przepływu"),
        _: bool = Depends(verify_token),
    ):
        if flow_id not in config["exposed_flows"]:
            raise HTTPException(status_code=404, detail=f"Przepływ {flow_id} nie jest udostępniony")
        flow_def = get_flow_definition(flow_id)
        if "error" in flow_def:
            raise HTTPException(status_code=500, detail=flow_def["error"])
        return flow_def

    @app.get(f"{config['api_prefix']}/flows", response_model=List[str])
    async def list_flows_endpoint(_: bool = Depends(verify_token)):
        return list_exposed_flows()

    return app


def run_api_server(host: Optional[str] = None, port: Optional[int] = None, debug: Optional[bool] = None):
    """Uruchamia serwer API."""
    if not FASTAPI_AVAILABLE:
        logger.error("FastAPI nie jest zainstalowane. Zainstaluj pakiet fastapi, aby korzystać z API.")
        return
    try:
        import uvicorn
    except ImportError:
        logger.error("Uvicorn nie jest zainstalowany. Zainstaluj pakiet uvicorn, aby uruchomić serwer API.")
        return

    config = load_api_config()
    server_host = host or config["host"]
    server_port = port or config["port"]
    app = create_api_app()
    if not app:
        return
    logger.info(f"Uruchamianie serwera API na {server_host}:{server_port}")
    uvicorn.run(app, host=server_host, port=server_port)


class TaskinityAPI:
    """Klasa do zarządzania API Taskinity."""

    def __init__(self):
        self.config = load_api_config()

    def expose_flow(self, flow_id: str) -> bool:
        return expose_flow(flow_id)

    def unexpose_flow(self, flow_id: str) -> bool:
        return unexpose_flow(flow_id)

    def list_exposed_flows(self) -> List[str]:
        return list_exposed_flows()

    def configure(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        debug: Optional[bool] = None,
        require_auth: Optional[bool] = None,
        auth_token: Optional[str] = None,
        allowed_origins: Optional[List[str]] = None,
        api_prefix: Optional[str] = None,
    ) -> Dict[str, Any]:
        for key, value in (
            ("host", host),
            ("port", port),
            ("debug", debug),
            ("require_auth", require_auth),
            ("auth_token", auth_token),
            ("allowed_origins", allowed_origins),
            ("api_prefix", api_prefix),
        ):
            if value is not None:
                self.config[key] = value
        save_api_config(self.config)
        return self.config

    def run_server(self, host: Optional[str] = None, port: Optional[int] = None, debug: Optional[bool] = None):
        run_api_server(host, port, debug)


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Użycie: python api.py [run|expose|unexpose|list|configure]")
        sys.exit(1)

    command = sys.argv[1]
    if command == "run":
        run_api_server(sys.argv[2] if len(sys.argv) > 2 else None, int(sys.argv[3]) if len(sys.argv) > 3 else None)
    elif command == "expose" and len(sys.argv) >= 3:
        fid = sys.argv[2]
        print(f"Udostępniono przepływ: {fid}" if expose_flow(fid) else f"Nie udało się udostępnić przepływu: {fid}")
    elif command == "unexpose" and len(sys.argv) >= 3:
        fid = sys.argv[2]
        print(
            f"Usunięto udostępnienie przepływu: {fid}"
            if unexpose_flow(fid)
            else f"Nie znaleziono udostępnienia przepływu: {fid}"
        )
    elif command == "list":
        flows = list_exposed_flows()
        print(f"Udostępnione przepływy ({len(flows)}):")
        for flow in flows:
            print(f"- {flow}")
    elif command == "configure":
        print("Aktualna konfiguracja:")
        print(json.dumps(load_api_config(), indent=2))
    else:
        print("Nieznane polecenie")
        print("Użycie: python api.py [run|expose|unexpose|list|configure]")
