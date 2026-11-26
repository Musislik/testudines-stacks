# Forgejo + Agent Runner (`stacks/forgejo`)

Tento stack nasazuje Forgejo LTS (`15`) a Forgejo Actions Runner (`13`) s lokálně sestaveným obrazem `agent-worker:latest` (`Dockerfile.agent`).

## Síťování a porty

- Web UI / HTTP Git: `127.0.0.1:3030` a `${TAILSCALE_IP}:3030` (interně v kontejneru port `3000`, aby nedocházelo ke kolizi s `stacks/web-client` na portu `3000`).
- SSH Git: `127.0.0.1:2222` a `${TAILSCALE_IP}:2222`.
- Výchozí `FORGEJO__server__ROOT_URL` je `http://${TAILSCALE_IP}:3030/`, takže kontejnery `agent-worker` v síti `forgejo-net` dokážou při `actions/checkout@v4` přistoupit k instanci bez potřeby externího DNS.

## Sestavení obrazu `agent-worker:latest`

Před prvním spuštěním (nebo při aktualizaci `Dockerfile.agent`) je nutné obraz sestavit:

```bash
docker compose --profile build build
```

(Ansible playbook `testudines-system/ansible/site.yml` provádí build automaticky přes `docker build -t agent-worker:latest -f /opt/stacks/forgejo/Dockerfile.agent /opt/stacks/forgejo`.)

## Jednorázová inicializace po prvním nasazení

1. Otevřete `http://<TAILSCALE_IP>:3030/`, založte administrátorský účet a zkopírujte registrační token runneru (*Site Administration → Actions → Runners*).
2. V `/opt/stacks/forgejo` zaregistrujte a nastartujte runner:
   ```bash
   docker compose run --rm runner create-runner-file \
     --connect --instance http://forgejo:3000 \
     --name testudines-runner --secret <RUNNER_TOKEN>
   docker compose up -d runner
   ```
3. Do cílových repozitářů hostovaných ve Forgejo zkopírujte šablony ze složky `templates/` (`.forgejo/workflows/agent-issue.yml`, `.forgejo/workflows/sync-github.yml`, `AGENTS.md`) a v nastavení repozitáře doplňte:
   - **Secrets:** `LLM_API_KEY`, `FORGEJO_AGENT_TOKEN`, `GITHUB_MIRROR_TOKEN`
   - **Variables:** `GITHUB_REPO`, volitelně `OPENCODE_MODEL`, `FORGEJO_URL`
