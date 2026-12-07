# Zprovoznění repozitáře ve Forgejo + Agent Runner

Stručný souhrn kroků pro zprovoznění celého účtu (jednorázově) a následně každého jednotlivého repozitáře.

---

## Část A: Jednorázově pro celý účet a server

### 1. Vygeneruj potřebné klíče a tokeny
- **Forgejo Access Token** (*Avatar → Nastavení → Aplikace → Vygenerovat nový token*):
  - `repository`: **Čtení a zápis**
  - `issue`: **Čtení a zápis**
  - `user`: **Pouze čtení** *(nutné pro `tea login` i API sync)*
  - `misc`: **Pouze čtení**
- **Google Gemini API klíč** (z Google AI Studio) → pro `LLM_API_KEY`.
- **GitHub Fine-grained PAT** (pro `GITHUB_MIRROR_TOKEN` v `.env` na *All repositories*):
  - `Contents`: **Read and write**
  - `Administration`: **Read and write** *(pro automatické zakládání nových repozitářů na GitHubu)*
  - *(+ `Workflows`: **Read and write**, pokud se synchronizují i `.github/workflows/`)*
- **Nextcloud App Password** *(jen pro `notes` / stahování PDF)*:
  - *Nextcloud → Nastavení → Zabezpečení → Zařízení a relace → Vytvořit nové heslo aplikace* (WebDAV používá HTTP Basic Auth `NEXTCLOUD_USER` + App Password).

### 2. Server: `/opt/stacks/forgejo/.env`
*(čtou kontejnery na serveru; omezení prefixů `FORGEJO_`/`GITHUB_` tady neplatí)*

| Proměnná | Povinnost | Hodnota / Poznámka |
|---|---|---|
| `TAILSCALE_IP` | **Povinné** | Výstup `tailscale ip -4` |
| `DOCKER_GID` | **Povinné** | Výstup `getent group docker \| cut -d: -f3` |
| `FORGEJO_DATA_DIR` | Doporučené | `/mnt/data-sync/forgejo` |
| `FORGEJO_RUNNER_DATA_DIR` | Doporučené | `/mnt/data-sync/forgejo-runner` |
| `GITHUB_MIRROR_OWNER` | **Povinné** *(pro GitHub sync)* | GitHub vlastník (např. `musislik`) |
| `GITHUB_MIRROR_TOKEN` | **Povinné** *(pro GitHub sync)* | GitHub Fine-grained PAT |
| `FORGEJO_SYNC_TOKEN` | **Povinné** *(pro sync)* | Forgejo Access Token |
| `FORGEJO_NOTES_REPO` | **Povinné** *(pro `notes-sync`)* | Název repa (výchozí `notes`) |
| `NEXTCLOUD_WEBDAV_URL` | **Povinné** *(pro `notes-sync`)* | např. `http://nextcloud/remote.php/dav/files/musislik/Poznámky/Škola` |
| `NEXTCLOUD_USER` | **Povinné** *(pro `notes-sync`)* | Uživatel v Nextcloudu |
| `NEXTCLOUD_PASSWORD` | **Povinné** *(pro `notes-sync`)* | Nextcloud App Password |
| `NEXTCLOUD_HOST_HEADER` | Podle potřeby *(pro `notes-sync`)* | Tailscale doména `...ts.net` (pokud `nextcloud` není v `NEXTCLOUD_TRUSTED_DOMAINS`) |
| `NOTES_SYNC_EXTRA_IGNORES` | Volitelné | např. `.forgejo,.gitignore,AGENTS.md,scripts` |

Po úpravě `.env` na serveru sestav obrazy (včetně `agent-worker:latest` s profilem `build`) a spusť Forgejo + sync služby (samotný `runner` se spustí v kroku 4 po doplnění tokenu a UUID):
```bash
cd /opt/stacks/forgejo
docker compose --profile build build
docker compose up -d --build forgejo github-sync nextcloud-notes-sync
```

### 3. Forgejo Web UI: **Nastavení účtu → Actions**
*(platí automaticky pro všechna tvoje repa; názvy v UI **nesmí** začínat `FORGEJO_`, `GITEA_`, `GITHUB_`)*

- **Tajemství (Secrets):**
  - `LLM_API_KEY` = Google Gemini API klíč
  - `AGENT_FORGEJO_TOKEN` = Forgejo Access Token
  - *(pro repo `notes` s PDF z Nextcloudu navíc: `NEXTCLOUD_USER`, `NEXTCLOUD_PASSWORD`)*
- **Proměnné (Variables):**
  - `OPENCODE_MODEL` = `google/gemini-4-hydrogen` *(doporučená výchozí volba)*
  - *(pro repo `notes` s PDF z Nextcloudu navíc: `NEXTCLOUD_WEBDAV_URL`)*
  - *(volitelně `INTERNAL_FORGEJO_URL`, výchozí v šablonách je `http://forgejo:3000`)*

### 4. Runner
V *Správa webu → Actions → Runners* ověř, že je `testudines-runner` (štítek `agent-worker`) online. Pokud ne:
1. Vytvoř runner ve Forgejo UI (*Správa webu → Actions → Runners → Vytvořit nový runner*), nebo ho zaregistruj přes CLI v kontejneru `forgejo` (nutno pod uživatelem `-u git`):
   ```bash
   cd /opt/stacks/forgejo
   SECRET=$(docker compose exec -T -u git forgejo forgejo forgejo-cli actions generate-secret)
   docker compose exec -T -u git forgejo forgejo forgejo-cli actions register \
     --name testudines-runner --secret "$SECRET"
   ```
2. Zapiš získaný token (případně `"$SECRET"`) do `runner-token.txt` se správným vlastníkem `1000:1000` a doplň vypsané `uuid` do `runner-config.yaml`:
   ```bash
   install -d -m 755 -o 1000 -g 1000 /mnt/data-sync/forgejo-runner
   printf '%s' '<RUNNER_TOKEN>' > /mnt/data-sync/forgejo-runner/runner-token.txt
   chown 1000:1000 /mnt/data-sync/forgejo-runner/runner-token.txt
   chmod 600 /mnt/data-sync/forgejo-runner/runner-token.txt
   ```
3. Odstraň případný starší soubor `.runner`, spusť runner a ověř log (po `docker system prune -a` je nutné znovu pustit i `docker compose --profile build build`):
   ```bash
   rm -f /mnt/data-sync/forgejo-runner/.runner
   cd /opt/stacks/forgejo
   docker compose --profile build build
   docker compose up -d runner
   docker compose logs --tail=30 runner
   ```

---

## Část B: Pro každé nové repozitář (3 kroky)

1. **Založ repo ve Forgejo** (nebo nech `github-sync` stáhnout existující repo z GitHubu).
2. **Nahraj šablony z `/opt/stacks/forgejo/templates/`:**
   - `.forgejo/workflows/agent-issue.yml`
   - `AGENTS.md` (uprav pravidla buildu/testů podle projektu)
   - *(Soubory `sync-github.yml` a `sync-from-github.yml` nepřidávej, pokud používáš centrální `github-sync` v `.env`.)*
   - *(Pokud repo používá starší workflow s `FORGEJO_AGENT_TOKEN` / `FORGEJO_URL`, přepiš je na `AGENT_FORGEJO_TOKEN` / `INTERNAL_FORGEJO_URL`.)*
3. **Vytvoř štítek `agent`:** *Problémy → Štítky → Nový štítek* s přesným názvem **`agent`**.

---

## Část C: Rychlé ověření
1. Založ testovací Issue a přidej štítek **`agent`** (nebo pod existující Issue/PR napiš komentář začínající `/agent`).
2. V záložce **Actions** sleduj `AI Agent Worker` → vytvoří větev `agent/issue-*` a otevře PR.
3. Po mergnutí do `main`/`master`/`releases` ověř sync na GitHub:
   ```bash
   docker compose exec github-sync python3 /app/github-sync.py --once
   ```
