#!/usr/bin/env python3
"""Carga do Parquet da TLC no Snowflake: stage interno + COPY INTO.

Uso:
    python scripts/snowflake_load.py setup
    python scripts/snowflake_load.py load --months 2024-01
    python scripts/snowflake_load.py load-zones

Decisões:
  - Credenciais vêm de SNOWFLAKE_* no ambiente; nada de senha em arquivo versionado.
  - O Parquet local sobe com PUT para um stage interno e entra com COPY INTO, que é
    o caminho de carga em massa do Snowflake. `dbt seed` não serve: dado fictício não
    prova nada sobre a fonte real.
  - Reaproveita os arquivos de `data/raw`, os mesmos que o Postgres consome — a
    comparação entre os dois warehouses é do mesmo dado, não de duas amostras.
  - O mapeamento do COPY é explícito e derivado do schema do próprio Parquet. Se a
    TLC mudar uma coluna, a carga falha com mensagem clara em vez de gravar nulo.
  - Colunas monetárias viram NUMBER(12,2): soma exata no teste de reconciliação e
    mesmo valor que o Postgres (double) para dados com duas casas.
  - Idempotente por arquivo de origem: apaga as linhas daquele `_source_file` antes
    do COPY, e FORCE = TRUE recarrega mesmo que o arquivo já esteja no stage.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

STAGE = "LANDING"
RAW_TABLE = "YELLOW_TRIPS"
AUDIT_COLUMNS = ("_source_file VARCHAR", "_loaded_at TIMESTAMP_NTZ")

# Unidade do timestamp no Parquet -> escala do epoch que o Snowflake devolve
# em $1. O cast direto ::TIMESTAMP_NTZ le o numero como SEGUNDOS (ano 54
# milhoes); TO_TIMESTAMP_NTZ(valor, escala) usa a unidade do arquivo.
_TS_SCALE = {"s": 0, "ms": 3, "us": 6, "ns": 9}

# Somadas em teste de reconciliação: precisam de escala fixa, não de double.
MONEY_COLUMNS = frozenset(
    {
        "fare_amount",
        "extra",
        "mta_tax",
        "tip_amount",
        "tolls_amount",
        "improvement_surcharge",
        "congestion_surcharge",
        "airport_fee",
        "total_amount",
    }
)

RAW_DIR = Path(
    os.getenv("RAW_DIR") or (Path(__file__).resolve().parents[1] / "data" / "raw")
)


def database() -> str:
    return os.getenv("SNOWFLAKE_DATABASE", "TLC").upper()


def connect():
    """Abre a conexão só na execução: o import do driver não pesa nos testes.

    Autentica por chave (SNOWFLAKE_PRIVATE_KEY_PATH) quando definida; senão usa
    SNOWFLAKE_PASSWORD. Com a chave presente o connector troca sozinho para
    key-pair (SNOWFLAKE_JWT) e ignora a senha.
    """
    private_key_path = os.getenv("SNOWFLAKE_PRIVATE_KEY_PATH")
    required = ["SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER"]
    if not private_key_path:
        required.append("SNOWFLAKE_PASSWORD")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise SystemExit(
            f"Variáveis ausentes: {', '.join(missing)}. Veja .env.example."
        )

    import snowflake.connector

    if private_key_path:
        auth = {
            "private_key_file": private_key_path,
            "private_key_file_pwd": os.getenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE") or None,
        }
    else:
        auth = {"password": os.environ["SNOWFLAKE_PASSWORD"]}
    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        role=os.getenv("SNOWFLAKE_ROLE", "ACCOUNTADMIN"),
        warehouse=os.getenv("SNOWFLAKE_WAREHOUSE", "TLC_WH"),
        database=database(),
        application="tlc-elt",
        **auth,
    )


def snowflake_type(field: pa.Field) -> str:
    """Tipo Snowflake para uma coluna do Parquet (sem introspecção do banco)."""
    name = field.name.strip().lower()
    if name in MONEY_COLUMNS and (
        pa.types.is_floating(field.type) or pa.types.is_integer(field.type)
    ):
        return "NUMBER(12,2)"
    if pa.types.is_timestamp(field.type):
        return f"TIMESTAMP_NTZ({_TS_SCALE[field.type.unit]})"
    if pa.types.is_date(field.type):
        return "DATE"
    if pa.types.is_boolean(field.type):
        return "BOOLEAN"
    if pa.types.is_integer(field.type):
        return "NUMBER(38,0)"
    if pa.types.is_floating(field.type):
        return "FLOAT"
    if pa.types.is_string(field.type) or pa.types.is_large_string(field.type):
        return "VARCHAR"
    raise SystemExit(f"tipo sem mapeamento para o Snowflake: {name} ({field.type})")


def parquet_columns(path: Path) -> list[tuple[str, str, str]]:
    """(coluna de origem, coluna de destino, tipo) na ordem do arquivo."""
    schema = pq.ParquetFile(path).schema_arrow
    return [(f.name, f.name.strip().lower(), snowflake_type(f)) for f in schema]


def _copy_expr(source: str, sf_type: str) -> str:
    """Expressão de carga da coluna.

    O leitor Parquet do Snowflake entrega TIMESTAMP como epoch na unidade do
    arquivo (aqui us); `::TIMESTAMP_NTZ` no Variant leria esse número como
    segundos (ano 54 milhões). Por isso TO_TIMESTAMP_NTZ(valor, escala).
    """
    if sf_type.startswith("TIMESTAMP_NTZ("):
        scale = sf_type[len("TIMESTAMP_NTZ(") : -1]
        return f'TO_TIMESTAMP_NTZ($1:"{source}"::NUMBER, {scale})'
    return f'$1:"{source}"::{sf_type}'


def copy_sql(db: str, filename: str, columns: list[tuple[str, str, str]]) -> str:
    """COPY INTO com mapeamento explícito: $1:"VendorID" -> vendorid NUMBER(38,0)."""
    selects = ",\n                ".join(
        _copy_expr(source, sf_type) for source, _, sf_type in columns
    )
    targets = ", ".join(dest for _, dest, _ in columns)
    return f"""
        copy into {db}.RAW.{RAW_TABLE} ({targets}, _source_file, _loaded_at)
        from (
            select
                {selects},
                regexp_substr(metadata$filename, '[^/]+$'),
                current_timestamp()
            from '@{db}.RAW.{STAGE}/{filename}'
        )
        file_format = (type = parquet)
        force = true
    """


def _existing_columns(cur, table: str) -> list[str]:
    cur.execute(
        "select column_name from information_schema.columns "
        "where table_schema = 'RAW' and table_name = %s order by ordinal_position",
        (table.upper(),),
    )
    return [row[0].lower() for row in cur.fetchall()]


def _create_raw_table(
    cur, table: str, columns: list[tuple[str, str, str]], audit: tuple[str, ...] = ()
) -> None:
    """Cria a tabela na primeira carga e recusa schema divergente depois disso."""
    existing = _existing_columns(cur, table)
    destination = [dest for _, dest, _ in columns] + [
        part.split()[0] for part in audit
    ]
    if existing:
        missing = [name for name in destination if name not in existing]
        extra = [name for name in existing if name not in destination]
        if missing or extra:
            raise SystemExit(
                f"Schema divergente entre o Parquet e raw.{table.lower()}.\n"
                f"  colunas ausentes na tabela: {missing}\n"
                f"  colunas ausentes no arquivo: {extra}\n"
                f"Se a fonte mudou, recrie a tabela: drop table "
                f"{database()}.raw.{table.lower()};"
            )
        return

    definitions = [f"{dest} {sf_type}" for _, dest, sf_type in columns]
    ddl = ", ".join(definitions + list(audit))
    cur.execute(f"create table if not exists {database()}.RAW.{table} ({ddl})")
    print(f"[schema] {database()}.RAW.{table} criada")


def setup(conn) -> None:
    """Database, schemas das camadas, stage de carga e as duas tabelas de raw."""
    db = database()
    warehouse = os.getenv("SNOWFLAKE_WAREHOUSE", "TLC_WH")
    with conn.cursor() as cur:
        cur.execute(
            f"create warehouse if not exists {warehouse} "
            "warehouse_size = XSMALL auto_suspend = 60 initially_suspended = TRUE"
        )
        cur.execute(f"create database if not exists {db}")
        for schema in ("RAW", "STAGING", "INTERMEDIATE", "MARTS"):
            cur.execute(f"create schema if not exists {db}.{schema}")
        cur.execute(f"create stage if not exists {db}.RAW.{STAGE}")
        cur.execute(
            f"create table if not exists {db}.RAW.TAXI_ZONES ("
            "locationid NUMBER(5,0), borough VARCHAR, zone VARCHAR, "
            "service_zone VARCHAR)"
        )
        cur.execute(
            "select current_account(), current_user(), current_role(), "
            "current_warehouse(), current_database()"
        )
        account, user, role, wh, _ = cur.fetchone()
    print(
        f"[setup] {db}: RAW/STAGING/INTERMEDIATE/MARTS, stage {STAGE}, "
        f"warehouse {wh}"
    )
    print(f"[setup] conta {account}, usuário {user}, role {role}")


def load(conn, months: list[str]) -> None:
    db = database()
    total = 0
    for month in months:
        path = RAW_DIR / f"yellow_tripdata_{month}.parquet"
        if not path.exists():
            raise SystemExit(
                f"{path} não existe. Baixe os arquivos com `make seed` "
                "(o mesmo data/raw que o Postgres usa)."
            )

        columns = parquet_columns(path)
        with conn.cursor() as cur:
            _create_raw_table(cur, RAW_TABLE, columns, AUDIT_COLUMNS)
            cur.execute(
                f"put file://{path} @{db}.RAW.{STAGE} "
                "AUTO_COMPRESS=FALSE OVERWRITE=TRUE"
            )
            removed = cur.execute(
                f"delete from {db}.RAW.{RAW_TABLE} where _source_file = %s",
                (path.name,),
            ).rowcount
            if removed:
                print(f"[idempotência] removidas {removed:,} linhas de {path.name}")

            # COPY INTO devolve uma linha por arquivo; o número de colunas varia
            # entre versões do Snowflake, então lemos por posição.
            result = cur.execute(copy_sql(db, path.name, columns)).fetchall()
            if not result:
                raise SystemExit(f"COPY INTO não retornou linha para {path.name}")
            # COPY INTO devolve: file, status, rows_parsed, rows_loaded, error_limit,
            # errors_seen, first_error, ... (1o campo e o arquivo).
            status, parsed, loaded, _error_limit, errors, first_error = result[0][1:7]
            total += loaded
        print(
            f"[load] {month}: {parsed:,} lidas, {loaded:,} gravadas, "
            f"status {status}, erros {errors}"
        )
        if first_error:
            raise SystemExit(f"COPY INTO falhou em {month}: {first_error}")

    with conn.cursor() as cur:
        rows = cur.execute(f"select count(*) from {db}.RAW.{RAW_TABLE}").fetchone()[0]
    print(f"[load] {db}.RAW.{RAW_TABLE}: {rows:,} linhas na tabela ({total:,} nesta execução)")


def load_zones(conn) -> None:
    path = RAW_DIR / "taxi_zone_lookup.csv"
    if not path.exists():
        raise SystemExit(
            f"{path} não existe. Baixe com `make seed` (scripts/load_zones.py)."
        )

    df = pd.read_csv(path)
    df.columns = [str(c).strip().lower() for c in df.columns]
    expected = {"locationid", "borough", "zone", "service_zone"}
    if not expected.issubset(df.columns):
        raise SystemExit(f"colunas inesperadas no lookup: {list(df.columns)}")

    db = database()
    from snowflake.connector.pandas_tools import write_pandas

    with conn.cursor() as cur:
        cur.execute(f"truncate table {db}.RAW.TAXI_ZONES")
    _, _, rows, _ = write_pandas(
        conn,
        df,
        "TAXI_ZONES",
        database=db,
        schema="RAW",
        quote_identifiers=False,
    )
    print(f"[load] {db}.RAW.TAXI_ZONES: {rows:,} linhas")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="cria database, schemas, stage e tabelas de raw")
    load_parser = sub.add_parser("load", help="sobe os Parquet e roda COPY INTO")
    load_parser.add_argument("--months", nargs="+", required=True)
    sub.add_parser("load-zones", help="carrega o lookup de zonas")
    args = parser.parse_args()

    conn = connect()
    try:
        if args.command == "setup":
            setup(conn)
        elif args.command == "load":
            load(conn, args.months)
        else:
            load_zones(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
