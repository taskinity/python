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

## 5. Zdalne API `api.taskinity.com` i synchronizacja z lokalnym Planfile

```bash
pip install 'taskinity[planfile]'
taskinity auth login

# Odczyt i zmiana ticketów na serwerze
taskinity remote status
taskinity remote list --project github.com/acme/app
taskinity remote create --project github.com/acme/app --title "Nowe zadanie"

# Podgląd synchronizacji (niczego nie zapisuje), a potem zapis
taskinity remote sync --project github.com/acme/app --path ~/src/app
taskinity remote sync --project github.com/acme/app --path ~/src/app --apply
```

- **Kierunek:** `--direction pull|push|both` (domyślnie `both`). `--label` ogranicza, które nowe tickety są kopiowane.
- **Zakres:** nowe, niezamknięte tickety z bieżącego sprintu. Potem scalane są tytuł, status i priorytet. Pozostałe pola
  są kopiowane tylko przy tworzeniu ticketu. Synchronizacja niczego nie usuwa.
- **Konflikty:** gdy to samo pole zmieniło się po obu stronach, ticket jest zgłaszany i pozostaje bez zmian. Wybór strony:
  `--conflict local|remote`. Status ticketu `in_progress` lub zamkniętego nigdy nie jest zmieniany lokalnie z serwera.
- **Wykonywanie:** tickety pobrane z serwera dostają `executor=human`, bez procesów URI i etykiet uruchamiających agentów.
  `--accept-executor` zachowuje te dane. Używaj go tylko wtedy, gdy ufasz każdemu, kto może pisać do projektu.
- **Token:** `TASKINITY_API_TOKEN` albo zapisane logowanie. Zapisany token jest wysyłany tylko do `taskinity.com`, jego
  subdomen i localhost. Inny adres API ustawia `TASKINITY_API_URL` lub `--api-url`.
- **Stan:** powiązania ID są w `.planfile/taskinity-remote.json`. Nie usuwaj tego pliku.
- **Kody wyjścia:** `0` – zgodne, `1` – błąd, `2` – konflikty do rozstrzygnięcia.

Zapis wymaga serwera z obsługą `POST` i `PATCH` dla ticketów. Jeśli serwer umie tylko czytać, polecenie kończy się błędem
`write_unsupported`. Do prób lokalnych służy `taskinity rest --root ~/workspaces` z `--api-url http://127.0.0.1:8765`.
