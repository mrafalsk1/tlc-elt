# Runbook — DAG `elt_tlc`

Operação local do pipeline ELT mensal (táxi de NYC). Roda todo dia 1º às 06:00
(America/Sao_Paulo), `catchup=False`, `max_active_runs=1`.

Ordem das tasks: `dbt_source_freshness` → `ingest_raw` → `dbt_build`.

## Retries e timeouts

| Task | `execution_timeout` | Retries |
|---|---|---|
| `dbt_source_freshness` | 10 min | 2, backoff exponencial (teto 30 min) |
| `ingest_raw` | 30 min | 2, backoff exponencial (teto 30 min) |
| `dbt_build` | 60 min | 2, backoff exponencial (teto 30 min) |

- `dagrun_timeout` do DAG: 3 h (limite da duração total do run).
- p95 medido (preencher após 3 runs): `dbt_source_freshness` medir · `ingest_raw` medir · `dbt_build` medir.
  Serve para calibrar os timeouts, não um SLA.

## (a) Onde ver logs

- Interface: http://localhost:8080 → DAG `elt_tlc` → run → task → **Log**.
- Terminal: `make logs` (segue o log do container `airflow`).
- Log de uma task específica: `docker compose exec airflow airflow tasks logs elt_tlc <task_id> <run_id>` (ou pela UI).

## (b) Falha no ingest (`ingest_raw`)

1. Ver o erro no log da task. Causas comuns: download do Parquet do mês indisponível,
   arquivo corrompido, timeout de 30 min.
2. Conferir `data/alerts/alerts.jsonl` (ver seção g): o alerta `task_failure` traz o `try_number`.
3. Se for falha transitória, o retry automático (2x, backoff) pode resolver sozinho.
4. Se não resolver: corrigir a causa e limpar a task na UI (**Clear**). Como a ingestão
   é idempotente por `_source_file`, limpar e reexecutar não duplica dados.

## (c) Falha no dbt (`dbt_build`)

1. Ver no log qual modelo/teste falhou (`Failure in test ...` ou `Database Error in model ...`).
2. Reproduzir localmente: `make dbt` (ou `make test-dbt` para só os testes).
3. Corrigir o modelo ou o dado de origem e limpar a task `dbt_build` na UI.
4. Não marcar a task como sucesso sem o `dbt build` ter passado.

## (d) Run travado ou demorado (sem `sla`)

- Não usamos `sla` do Airflow: no Airflow 2.x o SLA é relativo ao `logical_date`, que num
  DAG mensal (`0 6 1 * *`) fica ~31 dias no passado. Qualquer SLA curto dispararia em todo run.
- O controle é `execution_timeout` por task (10/30/60 min) + `dagrun_timeout` do DAG (3 h).
- Dois caminhos de alerta, conforme o que morreu:
  - falha de task (inclusive estouro do `execution_timeout`) → `on_failure_callback` de task →
    `type: task_failure`;
  - run inteiro morto pelo `dagrun_timeout` → `on_failure_callback` do DAG (contexto de DagRun,
    sem task) → `type: dagrun_failure`. As tasks ainda não terminadas ficam `skipped`.
- `dagrun_timeout` de 3 h é um **teto deliberado, menor que o pior caso teórico**: com
  retries completos o run pode levar até 345 min (3 tasks, retries 2, backoff até 30 min).
  O teto existe para um run travado não ocupar o slot mensal por dias; se ele estourar em
  um run normal, é sinal para investigar, não para aumentar o teto sem medir.
- Se um run estiver parado na UI: verificar a task em execução, o log e a linha de falha
  correspondente em `alerts.jsonl`. Ver `DECISIONS.md` D-10.

## (e) Alerta de qualidade (lacuna 3)

Ainda não implementado. Quando existir (Great Expectations + alerta), a falha de
checagem vai para o mesmo `alerts.jsonl` com `type` próprio e este item será
atualizado com o procedimento.

## (f) Reprocessar 1 mês sem duplicar

1. Na UI, abrir o run do mês desejado (ou disparar um run manual com a data do mês).
2. Limpar (**Clear**) as tasks `ingest_raw` e `dbt_build` daquele run.
3. Ou pela linha de comando, dentro do container:
   `docker compose exec airflow airflow dags trigger elt_tlc --logical-date 2024-02-01T06:00:00`
   (ajustar a data para o mês desejado).

Por que não duplica: `ingest.py` faz DELETE + INSERT por `_source_file` (D-05), e
`fct_trips` é delete+insert com `unique_key = trip_id` (D-03).

## (g) `alerts.jsonl`: onde fica e como ler

- Caminho: `data/alerts/alerts.jsonl` no host (no container: `/opt/airflow/data/alerts/alerts.jsonl`).
  Pode ser trocado pela variável `ALERTS_FILE`.
- Formato: uma linha JSON por alerta (JSONL, append-only). Campos:
  `ts`, `source`, `type`, `severity`, `dag_id`, `task_id`, `run_id`, `logical_date`, `message`, `details`.
- Tipo: `task_failure` (critical).
- Webhook opcional: defina `ALERT_WEBHOOK_URL` no ambiente do host (ou num `.env` ao lado do
  compose) antes de `docker compose up -d`. O compose repassa a variável ao container
  (vazia = desligado). Mesmo JSON, POST, timeout 5 s. Falha no webhook gera um warning no log
  sem a URL (ela pode conter token) e não interrompe o DAG; o JSONL continua sendo a fonte.
- `ALERTS_FILE` (opcional) troca o caminho do JSONL; também é repassada pelo compose.

Ler os últimos alertas:

```bash
tail -n 20 data/alerts/alerts.jsonl
```

Filtrar só falhas críticas (requer `jq`):

```bash
jq -c 'select(.severity == "critical")' data/alerts/alerts.jsonl
```

## (h) Alvo Snowflake (opcional)

Existe para provar o mesmo pipeline num warehouse de nuvem; a operação normal continua no
Postgres. Nenhum passo abaixo entra no CI.

1. Trial com warehouse **X-Small** e `auto_suspend = 60 s`. Exportar as variáveis da sessão
   (elas não entram no `make` por padrão):

   ```bash
   set -a; . ./.env; set +a   # depois de preencher SNOWFLAKE_* em .env
   ```

   Credenciais em `.env` (não versionado):

   | Variável | Valor |
   |---|---|
   | `SNOWFLAKE_ACCOUNT` | `ORG-CONTA` (ex.: `EICWRJS-ZQC10442`, AWS `us-east-1`) |
   | `SNOWFLAKE_USER` | o **`LOGIN_NAME`** (`SHOW USERS`; no trial é o e-mail da conta — não é o `CURRENT_USER()`) |
   | `SNOWFLAKE_PRIVATE_KEY_PATH` | caminho da chave privada PKCS#8 (recomendado) — ou `SNOWFLAKE_PASSWORD` como fallback |
   | `SNOWFLAKE_ROLE` | `ACCOUNTADMIN` (o `setup` cria warehouse/database/schema/stage) |
   | `SNOWFLAKE_WAREHOUSE` / `SNOWFLAKE_DATABASE` | `TLC_WH` / `TLC` (criados pelo `setup`) |

   Autenticação por chave (dispensa a senha):

   ```bash
   mkdir -p .snowflake_keys && chmod 700 .snowflake_keys
   openssl genrsa 2048 | openssl pkcs8 -topk8 -inform PEM -out .snowflake_keys/tlc_rsa_key.p8 -nocrypt
   openssl rsa -in .snowflake_keys/tlc_rsa_key.p8 -pubout -out .snowflake_keys/tlc_rsa_key.pub
   grep -v -- '-----' .snowflake_keys/tlc_rsa_key.pub | tr -d '\n'   # base64 para o worksheet
   ```

   No worksheet, uma vez: `ALTER USER <login_name> SET RSA_PUBLIC_KEY='<base64>';` (ou
   `RSA_PUBLIC_KEY_FP` / `RSA_PUBLIC_KEY_2_FP` se já houver chave). `.snowflake_keys/` está
   no `.gitignore`.

2. `make snowflake-venv` — cria `.venv-snowflake` a partir de `requirements-snowflake.txt`
   (driver separado, para o CI não carregar o conector).
3. `make snowflake-setup` — database, schemas `RAW`/`STAGING`/`INTERMEDIATE`/`MARTS`, stage
   `LANDING` e as tabelas de raw.
4. `make snowflake-load` — `PUT` + `COPY INTO` de 2024-01 e do lookup de zonas, reaproveitando
   os arquivos de `data/raw` que o Postgres usa.
5. `make snowflake-debug` e `make snowflake-dbt` — conexão e `dbt build` contra o Snowflake.
6. `make snowflake-lab LAB=<nome>` — experimentos nativos, um por vez:

   | Lab | O que faz |
   |---|---|
   | `cost` | créditos e US$ por milhão de corridas, consultas que mais leram bytes (ACCOUNT_USAGE) |
   | `cluster` | cluster key em `marts.fct_trips` e a queda de profundidade/partições lidas |
   | `cdc` | stream na fato + task que consome o stream (`EXECUTE TASK`; a task fica suspensa) |
   | `time-travel` | clone zero-copy, `DELETE` e restauração via `BEFORE (STATEMENT => ...)` |
   | `dynamic-table` | `dt_demand_daily` com `target_lag = '1 hour'` |
   | `governance` | masking policy + row access policy + tag, comparando ACCOUNTADMIN e `TLC_ANALYST` (Enterprise; no trial: `Unsupported feature 'MASKING POLICY'`) |

Se o `dbt debug` falhar no import do driver com `X509_V_FLAG_NOTIFY_POLICY`, o venv foi criado
sem os pins de `pyOpenSSL`/`cryptography`: rode `make snowflake-venv` de novo.


Diagnóstico de conexão e de dado:

- `JWT token is invalid` (250001): como ACCOUNTADMIN, rode
  `SELECT SYSTEM$GET_LOGIN_FAILURE_DETAILS('<uuid do erro>')`. Códigos vistos:
  `394300` = usuário do `iss` não existe → `SNOWFLAKE_USER` tem que ser o `LOGIN_NAME`;
  `394304` = fingerprint não bate com o `RSA_PUBLIC_KEY_FP`; `394306` = a chave privada não
  casa com a pública; `394307` = conta do token diferente da URL.
- `governance` neste trial: `000002 Unsupported feature 'MASKING POLICY'` (masking e row
  access policy são Enterprise). Os demais labs rodam.
- Depois de recarregar o raw (ex.: correção de timestamp), rode o build com
  `--full-refresh`: o incremental `delete+insert` por `trip_id` deixa as linhas antigas
  quando o hash muda.
- `COPY INTO` imprime `erros 0` numa carga perfeita; `erros_seen` é o 6º campo do resultado
  (`error_limit` é o 5º).
