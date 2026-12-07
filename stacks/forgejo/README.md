# Forgejo + Agent Runner (`stacks/forgejo`)

Tento stack nasazuje Forgejo LTS (`15`) a Forgejo Actions Runner (`13`) s lokálně sestaveným obrazem `agent-worker:latest` (`Dockerfile.agent`).

> Stručný kontrolní seznam pro zprovoznění účtu a nového repozitáře najdete v [REPO_SETUP.md](./REPO_SETUP.md).

## Síťování a porty

- Web UI / HTTP Git: `127.0.0.1:3030` a `${TAILSCALE_IP}:3030` (interně v kontejneru port `3000`, aby nedocházelo ke kolizi s `stacks/web-client` na portu `3000`).
- SSH Git: `127.0.0.1:2222` a `${TAILSCALE_IP}:2222`.
- Výchozí `FORGEJO__server__ROOT_URL` je `http://${TAILSCALE_IP}:3030/`, takže kontejnery `agent-worker` v síti `forgejo-net` dokážou při `actions/checkout@v4` přistoupit k instanci bez potřeby externího DNS.

## Sestavení obrazu `agent-worker:latest`

Před prvním spuštěním (nebo při aktualizaci `Dockerfile.agent`, případně po `docker system prune -a`, protože v `runner-config.yaml` je `force_pull: false`) je nutné obraz sestavit:

```bash
docker compose --profile build build
```

(Ansible playbook `testudines-system/ansible/site.yml` provádí build automaticky přes `docker build -t agent-worker:latest -f /opt/stacks/forgejo/Dockerfile.agent /opt/stacks/forgejo`.)

## Jednorázová inicializace po prvním nasazení

1. Otevřete `http://<TAILSCALE_IP>:3030/`, založte administrátorský účet a vytvořte runner v *Správa webu → Actions → Runners* (*Vytvořit nový runner*), čímž získáte jeho **UUID** a **Token**.
   Alternativně lze runner zaregistrovat přes CLI uvnitř běžícího kontejneru `forgejo` (nutno spustit pod uživatelem `git`, nikoliv `root`):
   ```bash
   cd /opt/stacks/forgejo
   SECRET=$(docker compose exec -T -u git forgejo forgejo forgejo-cli actions generate-secret)
   docker compose exec -T -u git forgejo forgejo forgejo-cli actions register \
     --name testudines-runner --secret "$SECRET"
   ```
   *(Příkaz vypíše **UUID** runneru; tajný token je `$SECRET`.)*
2. Uložte tajný token na disk (kontejner `forgejo-runner` běží pod UID `1000`, proto nastavte práva `0600` pro `1000:1000`):
   ```bash
   install -d -m 755 -o 1000 -g 1000 /mnt/data-sync/forgejo-runner
   printf '%s' '<RUNNER_TOKEN>' > /mnt/data-sync/forgejo-runner/runner-token.txt
   chown 1000:1000 /mnt/data-sync/forgejo-runner/runner-token.txt
   chmod 600 /mnt/data-sync/forgejo-runner/runner-token.txt
   ```
3. Doplňte získané `uuid` do `runner-config.yaml` pod `server.connections.testudines.uuid`, odstraňte případný starší soubor `.runner` a nastartujte runner (pokud ještě není sestaven lokální obraz `agent-worker:latest`, nejprve ho sestavte):
   ```bash
   rm -f /mnt/data-sync/forgejo-runner/.runner
   cd /opt/stacks/forgejo
   docker compose --profile build build
   docker compose up -d runner
   docker compose logs --tail=30 runner
   ```
4. Do cílových repozitářů hostovaných ve Forgejo zkopírujte šablony ze složky `templates/` (`.forgejo/workflows/agent-issue.yml`, případně pro jednotlivé repozitáře `sync-github.yml` / `sync-from-github.yml`, a `AGENTS.md`) a v nastavení repozitáře (nebo v **Nastavení účtu → Actions**) doplňte:
   - **Secrets:** `LLM_API_KEY`, `AGENT_FORGEJO_TOKEN`, případně `GH_MIRROR_TOKEN` *(Forgejo zakazuje prefixy `FORGEJO_`, `GITEA_`, `GITHUB_` v názvech Actions Secrets/Variables)*
   - **Variables:** `GH_MIRROR_REPO`, volitelně `OPENCODE_MODEL`, `INTERNAL_FORGEJO_URL`

## Centrální obousměrná synchronizace všech repozitářů (`github-sync`)

Služba `github-sync` v `compose.yaml` umí automaticky obousměrně synchronizovat **všechna ne-forkovaná repozitáře** jednoho vlastníka podle `.env`:

- **Nové repozitáře:** zakládají se obousměrně (nové repo na GitHubu → vytvoří se ve Forgejo se stejným `private` příznakem; nové repo ve Forgejo → vytvoří se na GitHubu jako `private`).
- **Forky:** přeskakují se na obou stranách.
- **Větve:**
  - **GitHub → Forgejo:** synchronizují se **všechny** větve.
  - **Forgejo → GitHub:** synchronizují se jen větve z `GITHUB_SYNC_PUSH_BRANCHES` (výchozí `main,master,releases`), takže pracovní větve `agent/*` a `sync/*` zůstávají jen ve Forgejo.
- **Konflikty (divergence):** při souběžných commitech na obou stranách se nic nepřepíše násilím; ve Forgejo se otevře PR z větve `sync/github-<větev>`.

Do `/opt/stacks/forgejo/.env` stačí doplnit:

```env
GITHUB_MIRROR_OWNER=musislik
GITHUB_MIRROR_TOKEN=<github_pat_s_pravem_repo_nebo_administration+contents>
FORGEJO_SYNC_TOKEN=<forgejo_api_token_uctu>
# Volitelné:
# FORGEJO_SYNC_OWNER=musislik
# GITHUB_SYNC_PUSH_BRANCHES=main,master,releases
# GITHUB_SYNC_INTERVAL=900
```

A spustit/restartovat službu:

```bash
docker compose up -d --build github-sync
# Okamžitý jednorázový běh a kontrola logů:
docker compose exec github-sync python3 /app/github-sync.py --once
```

## Obousměrná synchronizace poznámek (`nextcloud-notes-sync`)

Služba `nextcloud-notes-sync` v `compose.yaml` provádí deterministickou 3-way synchronizaci mezi Nextcloud WebDAV (`Poznámky`) a větví `main` repozitáře `musislik/notes` ve Forgejo:

- **Směr Nextcloud ↔ Git (`main`):** synchronizuje přidání, úpravy i mazání podle pravidel `.gitignore` v repozitáři (přes `git check-ignore`, navíc vždy ignoruje `.git` a případné vzory v `NOTES_SYNC_EXTRA_IGNORES`).
- **Konflikty:** při souběžné změně na obou stranách se `main` nepřepíše; Nextcloud verze se uloží do větve `sync/nextcloud-conflict-<timestamp>` a ve Forgejo se otevře Pull Request.
- **Hlídání `00_Inbox/`:** pro nové nebo nezpracované `*.md` (bez `dispatched: true` / `#dispatched`) i nově nahrané `*.pdf` v libovolné složce `00_Inbox/` založí ve Forgejo issue s labelem `agent`.
- **Síť:** kontejner je připojen k `forgejo-net` i `proxy-tier`, takže může komunikovat přímo s `http://nextcloud/remote.php/dav/files/...` (s volitelnou hlavičkou `NEXTCLOUD_HOST_HEADER`, pokud `nextcloud` není v `NEXTCLOUD_TRUSTED_DOMAINS`).

Do `/opt/stacks/forgejo/.env` doplňte:

```env
FORGEJO_NOTES_REPO=notes
# Volitelné (výchozí se dědí z FORGEJO_SYNC_TOKEN / FORGEJO_SYNC_OWNER):
# FORGEJO_NOTES_TOKEN=<forgejo_api_token_uctu>
# FORGEJO_NOTES_OWNER=musislik
NEXTCLOUD_WEBDAV_URL=http://nextcloud/remote.php/dav/files/musislik/Poznámky
NEXTCLOUD_USER=<nextcloud_uzivatel>
NEXTCLOUD_PASSWORD=<nextcloud_app_password>
# Pokud `nextcloud` není v NEXTCLOUD_TRUSTED_DOMAINS:
NEXTCLOUD_HOST_HEADER=testudines-vm.tailfc3888.ts.net
# Volitelné:
# NOTES_SYNC_INTERVAL=90
# NOTES_INBOX_DIRS=00_Inbox,Škola/00_Inbox
```

Sestavení agenta a spuštění synchronizace:

```bash
cd /opt/stacks/forgejo
docker compose --profile build build
docker compose up -d --build nextcloud-notes-sync
# Okamžitý jednorázový běh:
docker compose exec nextcloud-notes-sync python3 /app/nextcloud-notes-sync.py --once
```
