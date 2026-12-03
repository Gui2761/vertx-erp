# VERTYX ERP — Arquitetura de Alta Disponibilidade, Homologação Isolada e Zero Downtime Deployment

## 1. Separação Estrita de Ambientes

| Dimensão | Local (`local`) | Homologação (`homologacao`) | Produção (`producao`) |
| --- | --- | --- | --- |
| Domínio | `localhost:8000` | `homologacao.vertyxerp.com.br` | `vertyxerp.com.br` |
| App Fly.io | Docker / venv local | `vertyx-erp-homologacao` (`fly.staging.toml`) | `vertyx-erp` (`fly.toml`) |
| Settings Django | `tecnolmed.settings` (`DEBUG=True`) | `tecnolmed.homologation_settings` | `tecnolmed.settings` (`DEBUG=False`) |
| Banco de Dados | PostgreSQL local / SQLite testes | Banco PostgreSQL exclusivo de homologação | Banco PostgreSQL exclusivo de produção |
| Storage R2 / S3 | Disco local | Bucket `vertyx-homologacao` | Bucket exclusivo `vertyx-producao` |
| Sessão / Cache | Local | Banco PostgreSQL (`db`) / Redis isolado | Banco PostgreSQL (`db`) ou Redis (`KEY_PREFIX=vertyx:producao`) |
| Emissão Fiscal Live | Bloqueada (`False`) | **Bloqueada** (`FISCAL_NFSE_ADN_LIVE=False`, `FISCAL_NFSE_GATEWAY_LIVE=False`, erro em tentativas `PRODUCAO`) | Habilitada mediante certificado A1/credenciais do tenant |
| E-mails / Web Push | Console / Dummy | **Bloqueados** (`dummy.EmailBackend`, `VAPID_*=''`, `OUTBOUND_NOTIFICATIONS_ENABLED=False`) | SMTP / VAPID de produção |

## 2. Fluxo de Branches Protegidas e CI/CD

- `feature/*`: desenvolvimento diário; abre PR para `staging`.
- `staging`: homologação contínua -> após aprovação no pipeline (`test` + `docker`), realiza deploy automático para `vertyx-erp-homologacao` (`homologacao.vertyxerp.com.br`).
- `main`: **branch protegida de produção**. Proibido push direto; exige PR aprovado + status checks verdes (`Tests, Segurança e Expand-and-Contract` e `Build Docker Image`) + aprovação manual obrigatória no GitHub Environment `production`.
- `hotfix/*`: correção emergencial ramificada de `main`, testada em PR para `main` e sincronizada de volta em `staging`.

## 3. Zero Downtime Deployment & Encerramento Gracioso

1. `release_command` no `fly.toml` executa `python manage.py migrate_locked --noinput` **uma única vez** (com `pg_try_advisory_lock`) antes do roteamento mudar.
2. Estratégia `strategy = "bluegreen"` cria as novas máquinas verdes e somente chaveia o tráfego quando `/health/ready/` (banco + `is_draining() == False`) retorna HTTP `200`.
3. Ao receber `SIGTERM`, `gunicorn.conf.py` / `platform_core/lifecycle.py` ativa `begin_drain()`:
   - `/health/ready/` e `/health/` passam imediatamente a retornar `503` para que o proxy pare de enviar novas requisições.
   - Streams SSE (`operacao/realtime_views.py`) emitem `event: reconnect` (`retry: 1000`) e encerram suavemente.
   - Worker Uvicorn/Gunicorn dispõe de `graceful_timeout = 30s` (`kill_timeout = "30s"`) para finalizar transações OS/NFS-e/financeiras em voo.

## 4. Expand and Contract (Migrations Seguras)

- Toda alteração incompatível deve ocorrer em **2 ou mais releases**:
  1. **Expand**: adicionar colunas como `null=True` ou com `default`/`db_default`; criar novas tabelas mantendo colunas/tabelas antigas funcionais.
  2. **Deploy + Backfill**: atualizar o código para ler/escrever no novo formato enquanto preenche dados legados em lotes.
  3. **Contract** (release posterior, após drenagem): remover campos/tabelas obsoletos marcando a migration com `# SAFE_CONTRACT_APPROVED` após revisão.
- Comando automático de validação no CI: `python manage.py check_safe_migrations --git-base origin/main`.

## 5. Backup, Verificação e Disaster Recovery (DR)

- **Execução automática diária**: `.github/workflows/backup.yml` executa `python manage.py backup_db --retention=30` (envio off-site para `backups/producao/` no R2 + manifesto `.sha256.json`) seguido de `python manage.py verify_backup --min-records=1`.
- **RPO / RTO alvo**:
  - Backups lógicos diários (`dumpdata` + SHA-256) + PITR contínuo do provedor PostgreSQL gerenciado (**RPO < 5 min com PITR / max 24h lógico**).
  - **RTO**: < 15 minutos via restauração em instância PostgreSQL limpa e apontamento de `DATABASE_URL`.
- **Procedimento de Restore Drill**:
  1. Baixar último artefato do R2 ou apontar `--remote-key` em ambiente de homologação/teste.
  2. Executar `python manage.py verify_backup --file <arquivo.json.gz>`.
  3. Restaurar em banco limpo (`psql` / `pg_restore` para dump binário ou `migrate` + `loaddata` para `.json.gz`).

## 6. Rollback Seguro de Versão sem Perda de Dados

1. Identificar imagem estável anterior gravada pelo CI (ou `flyctl releases -a vertyx-erp --image`).
2. Executar rollback **apenas da imagem da aplicação** (nunca reverter banco em produção nem executar `migrate zero` destrutivo):
   ```sh
   flyctl deploy -a vertyx-erp --image <IMAGEM_ANTERIOR> --strategy rolling
   ```
3. Como todas as migrations passaram pela regra Expand-and-Contract, a versão `N-1` da aplicação continua compatível com o schema migrado na versão `N` e preserva 100% das OS, lançamentos e NFS-e gravados.
4. Para desligar somente uma funcionalidade problemática sem redeploy, ativar o **Kill Switch** em `/vertyx/saas/feature-flags/`.
