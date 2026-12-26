# Error Catalog — taskinity/python

Consumer error catalog for `taskinity` (`taskinity/rest_api.py`, `taskinity/remote_cli.py`, `taskinity/platform_cli.py`, `taskinity/ssh_deploy_broker.py`), aligned with `wellmanifest/logs`.

> Static catalog note: full `logs_check.py error-adoption` verification requires a pinned JSON error-catalog schema and individual `errors/{CODE}.md` runbooks when adopted at S5.

## Emitted Structured Error Codes

| Code | HTTP / Exit | Source | Summary |
| --- | --- | --- | --- |
| `missing_title` | 400 | `rest_api.py:315` | Ticket creation request is missing `title`. |
| `missing_ticket_id` | 400 | `rest_api.py:393` | OQLLM plan request is missing `ticket_id`. |
| `bad_request` | 400 | `rest_api.py:415` | Invalid request payload or parameter. |
| `invalid_request` | CLI exit 1 | `remote_cli.py:108` | Invalid remote CLI request arguments. |
| `project_not_found` | 404 | `rest_api.py:299` | Target project coordinate was not found. |
| `ticket_not_found` | 404 / exit 1 | `rest_api.py:339,347,367`, `remote_cli.py:73`, `platform_cli.py:451,485` | Requested ticket ID does not exist. |
| `not_found` | 404 | `rest_api.py:335,399,411`, `ssh_deploy_broker.py:315,347` | Route or resource was not found. |
| `revision_conflict` | 409 | `rest_api.py:405` | Expected revision does not match current ticket revision. |
| `ticket_locked` | 409 | `rest_api.py:407` | Ticket is in progress or closed and cannot be modified by this operation. |
| `payload_too_large` | 413 | `rest_api.py:413` | Request body exceeded the configured limit. |
| `planfile_unavailable` | 503 | `rest_api.py:409` | Planfile backend is unavailable. |
| `oqllm_error` | `exc.status` | `rest_api.py:403` | Upstream OQLLM routing or planning error. |

## Runbook Registration Rule

Whenever a new structured error code is emitted by `taskinity/`, register it in the table above.
