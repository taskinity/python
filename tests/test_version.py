import re
from pathlib import Path

from taskinity import __version__
from taskinity.mcp_server import TaskinityMCPServer
from taskinity.rest_api import build_openapi_spec


def test_every_place_reports_the_package_version(tmp_path):
    text = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^version = "(.+)"$', text, re.M).group(1) == __version__
    assert build_openapi_spec()["info"]["version"] == __version__
    server = TaskinityMCPServer(tmp_path)
    answer = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert answer["result"]["serverInfo"]["version"] == __version__
