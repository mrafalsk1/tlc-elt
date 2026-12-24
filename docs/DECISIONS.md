# Decisões técnicas — Projeto A

## D-01: Armazenamento de dados
- Banco: Postgres 16 (via docker-compose local; serviço Postgres no CI).
- Schema separado: `raw` (cópia fiel da fonte), `staging` (views), `intermediate` (views), `marts` (tabelas).
- Motivo: separa camada de bronze (raw), transformação lógica (staging/intermediate) e consumo (marts).

## D-02: dbt como engine de transformação
- dbt-core 1.8.2 + dbt-postgres 1.8.2.
- Modelos staging e intermediate são views; marts são tabelas (fato e agregações).
- Motivo: views evitam custo de armazenamento para camadas intermediárias; tabelas em marts otimizam leitura de agregações.

## D-03: Chave de deduplicação (trip_id)
- `trip_id = md5(vendor_id | pickup_at | dropoff_at | total_amount)` em marts/fct_trips.
- Motivo: a fonte NYC TLC não tem ID de corrida; um hash determinístico da chave natural permite delete+insert idempotente sem índice único na origem.

## D-04: Nenhuma linha descartada no intermediate
- int_trips_enriched mantém todas as linhas; outliers viram flags (is_out_of_period, has_zero_distance, is_long_trip, is_fast_trip).
- Motivo: o teste assert_revenue_reconciliation compara receita de staging e marts; qualquer filtro quebraria a reconciliação. As agregações em marts filtram por is_valid_trip.

## D-05: Ingestão idempotente
- ingest.py faz DELETE + INSERT por _source_file antes de carregar cada Parquet.
- Motivo: backfill ou reexecução do mesmo mês não duplica dados.

## D-06: CI sem deploy
- O CI roda no GitHub Actions apenas para validar (ruff + dbt build + dbt docs generate).
- Não há deploy para Render, Railway, VPS, AWS, etc.
- Motivo: projeto é de portfólio; o CI serve como prova de que o pipeline é válido.

## D-07: Geração de gráficos separada do dbt
- gerar_graficos.py lê de marts e salva PNGs em data/graficos/.
- Motivo: separa transformação (dbt) de visualização (matplotlib); o CI valida a geração dos 3 PNGs com uma conexão falsa (tests/unit/test_graficos.py), sem precisar de dados carregados.
- matplotlib==3.11.2 fixado em requirements.txt (antes só existia no container, o que quebrava o CI).

## D-08: Carga do lookup de zonas com truncate+insert
- load_zones.py usa TRUNCATE + INSERT, não `if_exists="replace"`.
- Motivo: mantém a estrutura da tabela (tipos, PK, índices, grants) e continua idempotente; o `replace` derrubava e recriava a tabela a cada carga.

## D-09: Terraform validado, nao aplicado
- `infra/terraform/` descreve o mesmo pipeline na AWS: bucket S3 da camada raw, RDS Postgres 16 como warehouse, Glue catalog + crawler sobre o prefixo `raw/` e a role de IAM dos dois.
- So `terraform fmt -check` + `terraform validate` rodam (job `terraform` do CI, sem credencial e sem state remoto). Nenhum recurso e criado.
- Motivo: o objetivo e demonstrar IaC com revisao e portao de CI, nao hospedar o projeto. Rodar continua sendo `docker compose` (D-06); aplicar custaria ~US$ 15-20/mes de RDS.
- A senha do RDS usa `manage_master_user_password` (Secrets Manager), entao nao existe segredo em codigo nem em `terraform.tfvars`.

## D-10: Controle de atraso sem sla do Airflow (dagrun_timeout + execution_timeout)
- O DAG elt_tlc nao usa sla nem sla_miss_callback.
- Motivo: no Airflow 2.x o SLA e contado a partir do logical_date. Num DAG mensal (0 6 1 * *) o run so dispara no fim do intervalo, entao o logical_date fica ~31 dias no passado e qualquer SLA curto dispara em todo run (alerta vira ruido).
- Controle adotado: execution_timeout por task (10/30/60 min) + dagrun_timeout do DAG (3 h).
- Alertas: falha de task vai para alerting.alert_failure (on_failure_callback de task). Run morto por dagrun_timeout vai para alerting.alert_dagrun_failure (on_failure_callback do DAG, contexto de DagRun; confirmado no scheduler do Airflow 2.10.5, que cria o callback com msg="timed_out"). dagrun_timeout NAO dispara o callback de task.
- dagrun_timeout de 3 h e um teto deliberado, menor que o pior caso teorico (345 min com retries completos): evita que um run travado ocupe o slot mensal por dias. Estouro em run normal = investigar, nao aumentar o teto sem medir.
- Revisitar se o DAG passar a ser diario/horario: ai sla volta a ter sentido.

## D-11: Qualidade com Great Expectations 1.x, em venv separado
- Regras em Pandas puro (scripts/quality/rules.py, testadas sem GX); o GX so roda em scripts/quality/gx_runner.py, unico modulo que importa great_expectations.
- Versao: great-expectations==1.25.0 (fluent API), freeze em requirements-quality.txt, venv .venv-quality (Python 3.12). Nao entra em requirements.txt.
- Motivo: validate e CI nao podem depender de GX (peso e instalacao); a checagem de qualidade e um passo a parte do ELT. A fluent API 1.x funcionou, entao nao foi preciso descer para 0.18.19.
- Regras sobre o schema cru (nomes do Parquet). O dbt normaliza depois.
- payment_type aceita 0-6 (contrato do dbt), nao 1-6 como o plano sugeria.
- Nao roda sobre os 9,5 M no CI: run manual, contagens registradas em DATA_CONTRACTS.md secao 10.
- Paridade: tests/unit/test_quality_parity.py roda as duas implementacoes sobre a fixture e compara as contagens por expectativa (pulado sem GX). Foi ele que mostrou que a FK nula divergia: `rules.py` contava o NaN como violacao e o `ExpectColumnValuesToBeInSet` do GX ignorava. Correcao: `pickup_zone_not_null`/`dropoff_zone_not_null` reportam o nulo e a FK ignora nulo nos dois motores.
- `dropoff_after_pickup` e regra composta (duas colunas): nao tem expectativa GX equivalente, entao e avaliada em `rules.py` e o runner usa a mesma funcao como complemento. Nao e fachada, e a unica regra que o GX nao cobre.

## D-12: Dagster como comparativo, em venv separado
- `dagster_project/definitions.py`: 2 assets (`raw_trips` le o Parquet cru; `daily_agg` agrega viagens e receita por dia em DuckDB) + schedule mensal `monthly_tlc_refresh`, no mesmo calendario do DAG de Airflow.
- Motivo: a lacuna 8 pede um segundo orquestrador. O objetivo e saber comparar, nao migrar: dbt e Airflow continuam sendo o pipeline real.
- O diretorio NAO se chama `dagster/` de proposito: um pacote local com esse nome sombrearia a lib `dagster` no import.
- Airflow vs Dagster, na pratica deste projeto:
  - Airflow organiza por **task** e agenda por tempo; o lineage entre etapas so existe se voce declarar XCom/dependencias.
  - Dagster organiza por **asset** (o dado e o contrato): `daily_agg` declara `raw_trips` como entrada, entao a dependencia e o proprio lineage. `dagster asset materialize --select 'raw_trips+'` rematerializa a linhagem inteira.
  - Dagster exige IO manager para persistir saida entre assets (aqui: fs padrao para o DataFrame e DuckDB para a tabela); Airflow nao persiste nada por padrao, cada task se vira.
  - Custo: Dagster e um framework maior (grpc, webserver, storage) para o mesmo fluxo; Airflow ja esta no compose e o dbt roda igual.
  - Quando escolher: Dagster quando o ativo (tabela/modelo) e o centro e o time quer lineage/particoes de primeira classe; Airflow quando o ecossistema de operadores prontos e a familiaridade pesam mais (caso deste projeto).
- Versoes: dagster==1.13.31, dagster-duckdb==0.29.31, duckdb==2.0.1 (requirements-dagster.txt). Validado em 2026-11-24: `definitions validate`, `asset list` e materializacao de `raw_trips+` (35 dias, 2.964.624 viagens, receita 79.456.384,28).
- O job de CI e opcional (paths filter) para nao engordar o build principal; `make validate` nao mudou.

## D-13: Features (dia x zona) e grafo de zonas como seed
- `features_daily_zone`: grao `(zone_id, trip_date)`, derivado de `agg_daily_demand` (que ja aplica `is_valid_trip`). Janela de 7 dias inclui o dia corrente; `trips_prev_day` (lag 1) e nulo na primeira data da zona, por definicao.
- Motivo do grao: uma linha por zona-dia e o formato que serve para previsao de demanda (serie por zona) sem precisar de pivot no consumo. Nao inclui flags de outlier por linha porque a selecao ja aconteceu em `agg_daily_demand`/`fct_trips`.
- Teste de grao: `dbt_utils` nao esta no projeto, entao a unicidade composta e um teste singular (`dbt/tests/assert_features_daily_zone_unique.sql`), e nao `unique_combination_of_columns`.
- Grafo: nos = zonas (`PULocationID`/`DOLocationID`), arestas dirigidas com peso = viagens. `pagerank` responde "quais zonas concentram fluxo estrutural"; `betweenness` responde "quais zonas sao passagem obrigatoria". Sao eixos diferentes: uma zona pode ter pagerank medio e betweenness alto (ex.: corredores).
- Por que seed commitado (e nao calcular dentro do dbt): o SQL do Postgres nao tem betweenness/pagerank, e um modelo Python externo no CI exigiria o Parquet de 9,5 M (que nunca entra no git). O seed tem 262 linhas, e deterministico a partir do script, e permite o join ser testado no CI. O custo e regenerar a mao quando os dados mudarem (`python scripts/build_knowledge_graph.py`).
- `features_zone_graph` faz LEFT JOIN de `dim_zones`: nenhuma zona some por nao ter aresta, e no CI (warehouse vazio) o modelo devolve 0 linhas em vez de quebrar os testes de relacionamento.
- Dependencias: networkx==3.7 (grafo) e scipy==1.18.1 (pagerank do networkx exige scipy). Ambas em `requirements.txt`, porque o teste unitario roda no `make validate`.
- CI passou a usar Python 3.12 em 2026-11-24: scipy 1.18 e networkx 3.7 exigem >=3.12, e o container do Airflow ja roda 3.12.9 — assim CI, container e venv local usam a mesma versao. Antes o CI estava em 3.11.
- Medido em 2026-11-24: 20.338 linhas de features diarias (261 zonas), 262 zonas e 37.255 arestas no grafo (9.554.778 viagens), script em 2,7 s.

## D-14: Alvo Snowflake no mesmo projeto dbt
- `dbt/profiles.yml` ganhou o output `snowflake`; credenciais so por `SNOWFLAKE_*` no ambiente. Modelos, testes e o seed sao os mesmos do Postgres: nao existe copia paralela de SQL por banco.
- O que nao era portavel virou macro de dispatch (`dbt/macros/cross_db.sql`): `epoch_seconds` (`extract(epoch ...)` vs `datediff`), `regex_extract` (`substring(x from ...)` vs `regexp_substr`) e `to_text` (`cast as text` vs `to_varchar`).
- Arredondamento: `round(x::numeric, 2)` nao e portavel. No Postgres `round` nao aceita double; no Snowflake `::numeric` sem precisao e NUMBER(38,0) e arredondaria a media para inteiro. Os modelos usam `::decimal(18,4)`, valido nos dois.
- Carga: `scripts/snowflake_load.py` faz PUT do Parquet em stage interno e `COPY INTO` com mapeamento explicito (`$1:"VendorID"` -> `vendorid`). `dbt seed` nao serve para o dado real: seed e dado ficticio, e o objetivo e provar a mesma fonte.
- Colunas monetarias viram NUMBER(12,2) na raw: o teste de reconciliacao soma esses valores e precisa de escala fixa, nao de double.
- Driver em venv separado (`.venv-snowflake`, `requirements-snowflake.txt`) porque o CI continua rodando so Postgres. `pyOpenSSL`/`cryptography` ficam pinados: o resolver instalava pyOpenSSL 22, que quebra com cryptography >= 42 (`X509_V_FLAG_NOTIFY_POLICY`).
- Motivo: demonstrar o mesmo pipeline num warehouse de nuvem sem reescrever a logica. O custo de warehouse e limitado por X-Small com `auto_suspend = 60`, criado pelo proprio `setup`.
- Camada nativa (`scripts/snowflake_lab.py`), fora do dbt e do CI, para recursos que nao existem no Postgres:
  - `cluster`: cluster key em `marts.fct_trips` e medicao de profundidade/particoes antes e depois;
  - `cdc`: stream na fato + task com `WHEN SYSTEM$STREAM_HAS_DATA` (a task fica suspensa; o run manual e `EXECUTE TASK`);
  - `time-travel`: clone zero-copy e restauracao por `BEFORE (STATEMENT => <query_id>)`, sem copia de dados;
  - `dynamic-table`: `dt_demand_daily` com `target_lag = '1 hour'`, declarativo em vez de agendado;
  - `governance`: masking policy em `total_amount`, row access policy por borough e tag `data_domain`, comparando o que cada role enxerga (nao roda no trial: masking/row access policy sao Enterprise);
  - `cost`: creditos e US$ por milhao de corridas lidos de `ACCOUNT_USAGE`, nao estimados.
  - Os objetos vivem em `OPS` e `SECURE` para nao interferir nas camadas raw/staging/intermediate/marts que o dbt gerencia.
- Autenticacao por chave (RSA 2048) em vez de senha: `profiles.yml` le `SNOWFLAKE_PRIVATE_KEY_PATH` e `snowflake_load.py` usa `private_key_file`; `SNOWFLAKE_PASSWORD` continua como fallback. A chave publica fica no usuario (`ALTER USER ... SET RSA_PUBLIC_KEY='<base64>'` ou `RSA_PUBLIC_KEY_FP`); a privada fica em `.snowflake_keys/` (600, fora do Git).
- `SNOWFLAKE_USER` e o `LOGIN_NAME`, nao o `CURRENT_USER()`: no trial o login e o e-mail da conta (`...@hotmail.com`). O connector assina o JWT com o usuario em MAIUSCULAS e o Snowflake responde `394300 JWT_TOKEN_INVALID_USER_IN_ISSUER` se nao for o login_name; `SYSTEM$GET_LOGIN_FAILURE_DETAILS('<uuid>')` (ACCOUNTADMIN) diz o codigo real.
- Tabelas do dbt nascem `transient` (dbt-snowflake): clone zero-copy de transient so vira transient (`create or replace transient table ... clone ...`); `time-travel` corrigido assim.
- Parquet `timestamp[us]` chega ao `$1` do COPY como epoch numerico na unidade do arquivo; `::TIMESTAMP_NTZ` le como SEGUNDOS (ano 54 milhoes). `copy_sql` usa `TO_TIMESTAMP_NTZ(valor, escala)` com a escala vinda de `field.type.unit` (`_TS_SCALE`).
- Literal SQL do Snowflake trata `\` como escape: `'(\d{4}-\d{2})'` chega ao regex como `(d{4}-d{2})` e `regexp_substr` devolve NULL. O padrao virou `([0-9]{4}-[0-9]{2})`, valido nos dois bancos (o macro `regex_extract` ficou).
- Snowflake nao aceita a clausula `window w7 as (...)` do Postgres: `features_daily_zone` repete a janela inline nos tres agregados.
- Stream do Snowflake nao grava UPDATE no-op (`set col = col` rende 0 linhas): o lab `cdc` faz flip real do `is_valid_trip` e desfaz no finally; `SYSTEM$STREAM_HAS_DATA` exige o nome do stream como string; `as rows` e palavra reservada (alias virou `linhas`).
- `COPY INTO` devolve `file, status, rows_parsed, rows_loaded, error_limit, errors_seen, first_error...`: o script lia `error_limit` como erros (imprimia "erros 1" com a carga perfeita).
- Edicao do trial nao tem masking/row access policy (`000002 Unsupported feature 'MASKING POLICY'`, Enterprise): `governance` fica documentado e nao roda; `cost`, `cluster`, `cdc`, `time-travel` e `dynamic-table` rodam.
- Depois de recarregar o raw com dado corrigido, o build precisa de `--full-refresh`: o incremental `delete+insert` por `trip_id` deixa as linhas antigas quando o hash muda.
