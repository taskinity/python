# Taskinity Platform Integration Guide

## 1. PersonAuth (`personauth.com`) & Lockerless (`lockerless.com`)

```bash
# Logowanie CLI przez RFC 8628 Device Grant
taskinity auth login
taskinity auth status

# Lista 18 platform ticketowych i zmiennych Planfile
taskinity vault providers

# Sprawdzenie obecności wpisów w lockerless.com (bez ujawniania wartości)
taskinity vault doctor --providers jira,linear,zendesk,github,gitlab,onedev
```

## 2. Struktura `[domain]/[org]/[project]` dla projektów operacyjnych (Non-Git) i Git

Taskinity obsługuje zarówno repozytoria Git, jak i projekty nieprogramistyczne (bez `.git`, np. finanse, HR, obsługa klienta, zakupy):

```bash
# Inicjalizacja projektu operacyjnego bez .git
taskinity workspace init ops.taskinity.com/finance/invoicing --kind operational --root ~/workspaces

# Skanowanie projektów Git + Non-Git Planfile
taskinity workspace scan --root ~/workspaces

# Plan migracji ze starej struktury <org>/<project> do [domain]/[org]/[project]
taskinity workspace migrate-plan --from-root ~/legacy --to-root ~/workspaces
```

## 3. Synchronizacja ticketów przez Planfile i orkiestracja OQLLM

```bash
# Tworzenie, podgląd i kolejka procesowa w Planfile
taskinity tickets create --project ops.taskinity.com/finance/invoicing --root ~/workspaces \
  --title "Weryfikacja faktur KSeF" --priority high --executor llm
taskinity tickets list --project ops.taskinity.com/finance/invoicing --root ~/workspaces
taskinity tickets next --project ops.taskinity.com/finance/invoicing --root ~/workspaces

# Synchronizacja z zewnętrzną platformą (dry-run domyślnie, --apply zapisuje)
taskinity tickets sync jira --project acme.atlassian.net/hr/onboarding --root ~/workspaces --apply

# Planowanie i orkiestracja kroków przez OQLLM
taskinity oqllm plan-ticket PLF-001 --project ops.taskinity.com/finance/invoicing --root ~/workspaces
taskinity oqllm run-queue --project ops.taskinity.com/finance/invoicing --root ~/workspaces --limit 5
```

## 4. CLI Shell, MCP, REST API i Wellman URI

```bash
# Interaktywny / potokowy CLI Shell
taskinity shell --root ~/workspaces

# Loopback REST API + /openapi.json
taskinity rest --port 8765 --root ~/workspaces

# Serwer MCP stdio (mutacje wymagają TASKINITY_MCP_ALLOW_MUTATION=1)
TASKINITY_WORKSPACE_ROOT=~/workspaces TASKINITY_MCP_ALLOW_MUTATION=1 taskinity mcp

# Wellman URI process
taskinity uri proc://taskinity/processes/queue '{"project":"ops.taskinity.com/finance/invoicing"}' --root ~/workspaces
```
