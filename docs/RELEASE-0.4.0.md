# Taskinity 0.4.0

Wersja 0.3.0 z opcją `--require-auth` daje pełny dostęp każdemu, kto ma ważny token PersonAuth.
**Jeśli udostępniasz tak serwer, przejdź na 0.4.0.**

## Zmień przed aktualizacją

- **`taskinity rest --require-auth` wymaga teraz listy uprawnień.** Bez pliku `~/.config/taskinity/grants.json`
  (albo `--grants PLIK`) serwer odrzuca każde żądanie do projektu. Format pliku opisuje [przewodnik](INTEGRATION-GUIDE.md).
- **Token musi być wydany aplikacji z pola `audiences`.** Token innej aplikacji PersonAuth daje `401`.
- **Zapis z nieaktualną wersją jest odrzucany.** `PATCH` z polem `expected_revision` zwraca `409`, jeśli ktoś zmienił
  ticket w międzyczasie.

Serwer uruchomiony bez `--require-auth` działa jak dotąd: tylko na tym komputerze i z pełnym dostępem.

## Nowe

- Osobne uprawnienia do odczytu, propozycji, priorytetu, dowodów, zapisu i synchronizacji, dla każdego projektu.
- `taskinity agent` i `taskinity mcp --agent`: pięć operacji dla agenta w chmurze, bez dostępu do plików.
- Potwierdzenia zmian ticketu: `GET …/tickets/{id}/receipts`.
- Adresy projektów sprawdza przypięty standard Scope 0.7.0.

## Poprawione

- Paczka znów buduje się w CI. Publikacja rusza tylko z tagu `v*` zgodnego z wersją paczki.
- Wersję w odpowiedziach REST i MCP serwer bierze z paczki.
