# Lockerless SSH Key + Twinerd VM + TellMesh (`service://`) Deploy & SSH Guide

Ten dokument opisuje bezhasłowe i bezrootowe wykonywanie wdrożeń oraz udostępnianie usługi SSH przez **Lockerless** + **VM Twinerd** + **TellMesh**, zgodnie ze standardem `wellmanifest/scope` (`SCOPE-DERIVED-001`).

## 1. Zapisanie klucza źródłowego SSH CA w Lockerless

Klucz prywatny User CA (`ca_ed25519`) nigdy nie trafia do repozytorium ani do tokenów konsumentów:

```bash
python3 - <<'PY'
import base64, json, pathlib, ssl, urllib.request
cred = json.loads((pathlib.Path.home() / ".config/lockerless/credentials.json").read_text())
b64 = base64.b64encode((pathlib.Path.home() / ".config/lockerless/ssh-ca/ca_ed25519").read_bytes()).decode("ascii")
req = urllib.request.Request(
    cred["base"].rstrip("/") + "/api/v1/secrets/plesk-ssh-ca",
    data=json.dumps({
        "origin": "https://prototypowanie.pl",
        "field": "api_key",
        "value": b64,
        "note": "SSH User CA ed25519 private key (base64 PEM)",
    }).encode("utf-8"),
    method="PUT",
    headers={
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cred['token']}",
        "X-Requested-With": "lockerless",
    },
)
with urllib.request.urlopen(req, timeout=10, context=ssl.create_default_context()) as r:
    print(r.status)
PY
```

## 2. Tryb bezpośredni z Lockerless (`ecosys-ssh-cert` bez lokalnego pliku CA)

Narzędzie `ecosys-ssh-cert` obsługuje flagę `--ca-from-lockerless plesk-ssh-ca` (dzierżawa `lease.issue` na 30 s, klucz dekodowany wyłącznie w `/dev/shm` `0600` i natychmiast nadpisywany zerami w `trap`):

```bash
ECOSYS_CA_LOCKERLESS_ENTRY=plesk-ssh-ca \
ECOSYS_CA_ORIGIN=https://prototypowanie.pl \
  ./scripts/plesk-publish.sh cert-apply --ticket ticket-003
```

## 3. Usługa w VM Twinerd wystawiona przez TellMesh (`taskinity deploy-broker`)

Wewnątrz izolowanej VM Twinerd działa loopbackowy broker `taskinity deploy-broker`, który ma wyłączny dostęp do dzierżawy `plesk-ssh-ca` (przez `LOCKERLESS_TOKEN` w środowisku VM). Konsumenci zewnętrzni (OQLLM, CI, agenci) łączą się przez tunel TellMesh (`service://twinerd.com/taskinity/prod/deploy-broker`) używając **odrębnego** `derived_credential_ref` (`twinerd-ssh-twinerd.com-taskinity-prod-vm01` → `TASKINITY_BROKER_DERIVED_TOKEN`).

### Manifest usługi dla TellMesh / `twinerd/prepanel`

```bash
PYTHONPATH=. python3 -m taskinity deploy-broker --print-manifest
```

### Uruchomienie brokera wewnątrz VM Twinerd

```bash
# Token źródłowy VM (dostarczony np. przez `lockerless exec`) oraz token pochodny dla konsumentów:
export TASKINITY_BROKER_DERIVED_TOKEN="<derived-service-token>"
PYTHONPATH=. python3 -m taskinity deploy-broker \
  --host 127.0.0.1 \
  --port 9443 \
  --scope scope://twinerd.com/taskinity/prod \
  --service-ref service://twinerd.com/taskinity/prod/deploy-broker \
  --derived-ref twinerd-ssh-twinerd.com-taskinity-prod-vm01 \
  --ca-entry plesk-ssh-ca \
  --ca-origin https://prototypowanie.pl \
  --ssh-target deploy@prototypowanie.pl \
  --known-hosts ~/.ssh/known_hosts
```

### Punkty końcowe brokera

| Metoda | Ścieżka | Auth | Opis |
| :--- | :--- | :--- | :--- |
| `GET` | `/v1/health` | Publiczne (bez sekretów) | Status brokera, `scope://`, `service://`, `derived_credential_ref` |
| `GET` | `/v1/manifest` | Publiczne (bez sekretów) | Manifest `prepanel.service-catalog/v1` do rejestracji w TellMesh |
| `GET` | `/v1/status/{domain}?ticket=ticket-NNN` | Bearer `derived` | Status domeny z allowlisty przez efemeryczny certyfikat |
| `POST` | `/v1/deploy/{domain}?ticket=ticket-NNN` | Bearer `derived` | Walidacja `.tar.gz` + podpis certyfikatu CA w `/dev/shm` + zwrot `ecosys.ops-receipt/v1` |
| `POST` | `/v1/ssh-cert` | Bearer `derived` | Podpis przesłanego klucza publicznego krótkotrwałym certyfikatem `force-command` (klucz CA nie opuszcza VM) |
