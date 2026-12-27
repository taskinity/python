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

### Uprawnienia przy `--require-auth`

`taskinity rest --require-auth` sprawdza token w PersonAuth (`iss`, `aud`, `exp`), a następnie szuka zgody
operatora w pliku `~/.config/taskinity/grants.json` (inny plik: `--grants` albo `TASKINITY_GRANTS_PATH`).
**Bez tego pliku serwer odrzuca każde żądanie do projektów (HTTP 403).** Sam token PersonAuth nie daje dostępu.

```json
{
  "schema": "taskinity.access-grants/v1",
  "audiences": ["<client_id aplikacji w PersonAuth>"],
  "grants": [
    {
      "iss": "https://personauth.com",
      "sub": "<sub z /oauth/userinfo>",
      "scope": "scope://github.com/acme/projekt",
      "operations": ["tickets.read", "tickets.propose"],
      "expires_at": "2027-01-31T00:00:00Z"
    }
  ]
}
```

| Operacja | Pozwala na |
|---|---|
| `tickets.read` | listę i odczyt zadań, kolejkę, wpis projektu na liście przestrzeni |
| `tickets.propose` | nowe zadanie dla człowieka, bez etykiet, procesów URI i podniesionego priorytetu |
| `tickets.priority` | zmianę priorytetu |
| `evidence.submit` | dopisanie notatki z dowodem |
| `tickets.write` | zmianę statusu, tytułu i stanu wykonania oraz wybór wykonawcy |
| `tickets.sync` | synchronizację z zewnętrzną platformą |
| `workspace.init` | utworzenie projektu o podanym zakresie |
| `oqllm.plan`, `oqllm.route` | plan zadania i zapytania do OQLLM (`oqllm.route` nie zależy od projektu) |

Plik jest czytany przy każdym żądaniu, więc usunięcie zgody działa od razu. Błąd w jednym wpisie wyłącza cały plik.
Zakres musi pasować dokładnie; `expires_at` jest opcjonalne i wymaga strefy czasowej. Serwer nadal słucha tylko
na `127.0.0.1`. Bez `--require-auth` działa jak dotąd, z pełnym dostępem lokalnego operatora.

Adres `scope://` musi spełniać normę [wellmanifest/scope](https://github.com/wellmanifest/scope) 0.7.0: małe litery, cyfry
i łączniki. Projektu, którego ścieżka tego nie spełnia (np. `github.com/Acme/My.App`), nie można wpisać do zgody, więc przy
`--require-auth` serwer odpowiada `403`. Wpis z takim adresem wyłącza cały plik zgód. Bez `--require-auth` takie projekty
działają jak dotąd. Parser normy to niezmieniona kopia w `taskinity/_vendor`; źródło i skrót podaje `scope.lock.json`.

### Logowanie agenta (RFC 8628)

Agent powinien mieć własnego klienta PersonAuth, `taskinity-agent`, z zakresem `openid` i krótkim tokenem. Właściciel raz
zatwierdza kod na stronie `/device`. O tym, co agent może zrobić, decyduje plik zgód; do odczytu wystarcza `tickets.read`.

```bash
taskinity auth login --client-id taskinity-agent --scope openid
```

W pliku zgód serwera wpisz wtedy `"audiences": ["taskinity-agent"]`. Klient musi być najpierw zarejestrowany w PersonAuth
(`infra/deploy/register-client.php --device`). Dopóki nie jest, domyślnym klientem CLI pozostaje `lockerless-cli`.

Cały przebieg można sprawdzić na własnym komputerze, bez personauth.com. Trwa to około 75 sekund:

```bash
python3 scripts/device_sign_in_pilot.py --portal <katalog personauth/personauth-com>
```

Pilot uruchamia prawdziwy portal, CLI i REST z tymczasową bazą. Sprawdza jednorazowe zatwierdzenie, odstęp między
pytaniami, wydawcę i klienta w tokenie, dostęp tylko do odczytu, odmowę, cofnięcie i wygaśnięcie.

### Sześć operacji dla agenta chmurowego

Agent dostaje tylko te operacje. Działają tak samo przez MCP i z wiersza poleceń, bo obie drogi wysyłają to samo
żądanie do REST API. O dostępie decyduje serwer.

| Operacja | Wymagana zgoda | Co robi |
|---|---|---|
| `list_tickets`, `get_ticket` | `tickets.read` | odczytuje zadania |
| `propose_priority` | `tickets.priority` | zmienia priorytet czekającego zadania; wymaga `expected_revision` z odczytu |
| `record_gap` | `evidence.submit` | dopisuje do zadania pytanie o brakujący fakt |
| `read_receipt` | `tickets.read` | podaje, kto, kiedy i które pola zmienił |
| `read_evidence` | `tickets.read` | podaje dowody w kolejności zapisu; z `cursor` tylko te dopisane później |

```bash
taskinity mcp --agent --api-url http://127.0.0.1:8765     # serwer MCP (stdio) tylko z tymi operacjami
taskinity agent get-ticket --project github.com/acme/app --ticket-id PLF-001
taskinity agent propose-priority --project github.com/acme/app --ticket-id PLF-001 \
  --priority high --expected-revision '2026-12-25T21:47:35.292817+00:00'
```

Agent nie może tą drogą uruchomić zadania, zmienić jego statusu ani wykonawcy, zajrzeć do plików ani do Lockerless. Zmiany
sprzed tej wersji w projektach bez pakietu `planfile` nie mają potwierdzeń. `read_receipt` działa z `taskinity rest`;
publiczne `api.taskinity.com` nie ma jeszcze tej ścieżki. MCP działa lokalnie przez stdio: usługa w chmurze, która
nie potrafi uruchomić lokalnego procesu, potrzebuje osobnego, uzgodnionego połączenia.

#### Wznawianie odczytu dowodów

`read_evidence` (REST: `GET …/tickets/{id}/evidence?cursor=…&limit=1..200`) zwraca `receipts`, `cursor` i `has_more`.
Zachowaj `cursor` i podaj go następnym razem, żeby dostać tylko nowe wpisy. Gdy `has_more` ma wartość `true`, od razu
pobierz kolejną stronę. Kursor tworzy i sprawdza Planfile; nie odczytuj go ani nie zmieniaj.

| Odpowiedź | Znaczenie |
|---|---|
| `409 ticket_evidence_cursor_expired` | zapisane wcześniej dowody się zmieniły; wyjaśnij to, zanim zaczniesz od początku |
| `409 ticket_evidence_cursor_scope_mismatch` | kursor pochodzi z innego zadania lub magazynu |
| `422 ticket_evidence_cursor_invalid` | kursor jest pusty lub uszkodzony |
| `501 evidence_pages_unsupported` | projekt nie używa Planfile albo Planfile jest starszy niż 0.1.132 |

Strona zawiera tylko dowody. Zmiany pól zadania i wspólną historię według czasu nadal podaje `read_receipt`.

### Równoległe zmiany zadania

Każde zadanie ma pole `revision`. Odeślij je w `PATCH` jako `expected_revision`: jeśli ktoś zmienił zadanie po Twoim
odczycie, serwer odpowie `409 revision_conflict` i nic nie zapisze. Traktuj tę wartość jako nieprzezroczystą. W magazynie
JSON jest liczbą, a w projekcie z pakietem `planfile` tekstem. Pola `expected_revision` nie można łączyć z `execution_state`
w projekcie z pakietem `planfile`.

Osoba z samą zgodą `tickets.priority` nie zmieni priorytetu zadania w toku ani zamkniętego (`409 ticket_locked`).
Historia zadania zapisuje autora jako `personauth:<sub>`.

Projekt, który ma sprinty Planfile (`.planfile/sprints`), wymaga pakietu `planfile`. Gdy nie można go otworzyć, polecenia
kończą się błędem, a REST odpowiada `503 planfile_unavailable`. Taskinity nie zakłada wtedy drugiego magazynu JSON.
`TASKINITY_REQUIRE_PLANFILE=1` wymusza to dla wszystkich projektów.

### Gotowość projektu

```bash
taskinity tickets readiness --project github.com/acme/app --confirmations potwierdzenia.json > snapshot.json
```

Polecenie opisuje fakty o ticketach dla profilu Wellm `deployment-readiness`. Niczego nie zmienia i samo nie ocenia
gotowości; robi to Wellm. Status `done` to deklaracja. Liczy się jako dowód dopiero z potwierdzeniem dokładnie tej
rewizji ticketu:

```json
{
  "schema": "taskinity.readiness-confirmations/v1",
  "scope": "scope://github.com/acme/app",
  "confirmations": [{"ticket_id": "PLF-001", "revision": 3, "verified_by": "validator"}]
}
```

Potwierdzenie starszej rewizji, nieznany status i blokujący ticket spoza listy dają `uncertain`, a nie gotowość. Taskinity
nie sprawdza, kim jest `verified_by`; plik musi pochodzić z zaufanego źródła.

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
