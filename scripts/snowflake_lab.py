#!/usr/bin/env python3
"""Experimentos com recursos nativos do Snowflake sobre o TLC ELT.

Cada lab é independente e idempotente, e vive fora das camadas do dbt: objetos em
`OPS` (CDC, time travel) e `SECURE` (governança). Nada aqui roda no CI nem no
Postgres — é a camada que só existe no alvo de nuvem.

Uso:
    python scripts/snowflake_lab.py cost
    python scripts/snowflake_lab.py cluster
    python scripts/snowflake_lab.py cdc
    python scripts/snowflake_lab.py time-travel
    python scripts/snowflake_lab.py dynamic-table
    python scripts/snowflake_lab.py governance

Custo: tudo roda em X-Small. Dois labs tocam dados do pipeline:
`cluster` adiciona cluster key em `marts.fct_trips` (reclustering em background) e
`time-travel` apaga e restaura uma fatia de `marts.agg_daily_demand`. Os demais só
criam objetos novos.
"""

from __future__ import annotations

import argparse
import json
import os
import time

from snowflake_load import connect, database

# Zona 132 = JFK. Cardinalidade alta o bastante para o cluster key ter efeito.
CLUSTER_FILTER = "pickup_zone_id = 132"
CLUSTER_KEY = "(pickup_zone_id)"


def warehouse() -> str:
    return os.getenv("SNOWFLAKE_WAREHOUSE", "TLC_WH").upper()


def credit_rate() -> float:
    """US$ por crédito; Enterprise em us-east-1 é 3.00. Ajustável por ambiente."""
    return float(os.getenv("SNOWFLAKE_CREDIT_USD", "3.0"))


def _scalar(cur, sql: str, params=None):
    cur.execute(sql, params) if params else cur.execute(sql)
    row = cur.fetchone()
    return row[0] if row else None


def _show(cur, sql: str, params=None) -> None:
    """Executa e imprime o resultado como tabela de texto."""
    cur.execute(sql, params) if params else cur.execute(sql)
    if cur.description is None:
        print("  (sem resultado)")
        return
    headers = [column[0].lower() for column in cur.description]
    rows = cur.fetchall()
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(str(value)))
    print("  " + " | ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print("  " + "-+-".join("-" * w for w in widths))
    for row in rows:
        print("  " + " | ".join(str(v).ljust(w) for v, w in zip(row, widths)))


def _timed(cur, sql: str) -> tuple[float, str]:
    started = time.perf_counter()
    cur.execute(sql)
    cur.fetchall()
    return time.perf_counter() - started, cur.sfqid


# --------------------------------------------------------------------------
# Custo: o que o pipeline gastou, medido pelo próprio Snowflake (ACCOUNT_USAGE).
# --------------------------------------------------------------------------


def lab_cost(conn) -> None:
    db = database()
    rate = credit_rate()
    with conn.cursor() as cur:
        print("créditos por warehouse (7 dias; ACCOUNT_USAGE tem latência de até 45 min)")
        _show(
            cur,
            """
            select warehouse_name,
                   round(sum(credits_used), 4) as credits
            from snowflake.account_usage.warehouse_metering_history
            where start_time >= dateadd(day, -7, current_timestamp())
            group by 1
            order by 2 desc
            """,
        )

        credits = _scalar(
            cur,
            """
            select coalesce(sum(credits_used), 0)
            from snowflake.account_usage.warehouse_metering_history
            where start_time >= dateadd(day, -7, current_timestamp())
            """,
        )
        rows = _scalar(cur, f"select count(*) from {db}.marts.fct_trips")
        credits_per_million = (float(credits) / (rows / 1_000_000)) if rows else 0.0

        print(
            f"\n  {float(credits):.4f} créditos = US$ {float(credits) * rate:.2f} "
            f"(US$ {rate:.2f}/crédito) para {rows:,} corridas"
        )
        print(
            f"  US$ {credits_per_million * rate:.4f} de compute por milhão de "
            "corridas processadas"
        )

        print("\nconsultas que mais leram bytes (7 dias)")
        _show(
            cur,
            """
            select query_id,
                   round(bytes_scanned / 1e9, 3) as gb,
                   round(total_elapsed_time / 1000.0, 1) as segundos,
                   left(query_text, 60) as query
            from snowflake.account_usage.query_history
            where start_time >= dateadd(day, -7, current_timestamp())
            order by bytes_scanned desc
            limit 8
            """,
        )


# --------------------------------------------------------------------------
# Clustering: mede profundidade e tempo de uma consulta filtrada por zona.
# --------------------------------------------------------------------------


def _clustering(cur, db: str) -> tuple[int, float]:
    payload = _scalar(
        cur,
        f"select system$clustering_information('{db}.marts.fct_trips', "
        f"'{CLUSTER_KEY}')",
    )
    if payload is None:
        raise SystemExit("sem informação de clustering: a tabela está vazia?")
    info = json.loads(payload)
    return int(info["total_partition_count"]), float(info["average_depth"])


def lab_cluster(conn) -> None:
    db = database()
    with conn.cursor() as cur:
        # Result cache esconderia a diferença de leitura entre as duas execuções.
        cur.execute("alter session set use_cached_result = false")

        partitions_before, depth_before = _clustering(cur, db)
        seconds_before, query_before = _timed(
            cur, f"select count(*) from {db}.marts.fct_trips where {CLUSTER_FILTER}"
        )

        cur.execute(f"alter table {db}.marts.fct_trips cluster by {CLUSTER_KEY}")

        # Reclustering é assíncrono: espera a profundidade cair (até 3 min).
        partitions_after, depth_after = partitions_before, depth_before
        deadline = time.time() + 180
        while time.time() < deadline:
            partitions_after, depth_after = _clustering(cur, db)
            if depth_after < depth_before:
                break
            time.sleep(10)

        seconds_after, query_after = _timed(
            cur, f"select count(*) from {db}.marts.fct_trips where {CLUSTER_FILTER}"
        )

        print(f"  cluster key: {CLUSTER_KEY} em marts.fct_trips")
        print(f"  partições: {partitions_before} -> {partitions_after}")
        print(f"  profundidade média: {depth_before:.2f} -> {depth_after:.2f}")
        print(f"  consulta filtrada: {seconds_before:.2f}s -> {seconds_after:.2f}s")
        print(f"  query ids: {query_before}, {query_after}")
        print(
            "  (profundidade 1 = cada partição só tem uma faixa do cluster key; "
            "quanto menor, menos partições a consulta lê)"
        )


# --------------------------------------------------------------------------
# CDC: stream na fato + task que consome o stream e grava as mudanças.
# --------------------------------------------------------------------------


def lab_cdc(conn) -> None:
    db = database()
    stream = f"{db}.OPS.FCT_TRIPS_STREAM"
    with conn.cursor() as cur:
        cur.execute(f"create schema if not exists {db}.ops")
        cur.execute(
            f"""
            create table if not exists {db}.ops.trips_changes (
                trip_id varchar,
                pickup_at timestamp_ntz,
                dropoff_at timestamp_ntz,
                pickup_zone_id number(38,0),
                total_amount number(12,2),
                is_valid_trip boolean,
                change_type varchar(6),
                change_is_update boolean,
                captured_at timestamp_ntz
            )
            """
        )
        cur.execute(
            f"create or replace stream {db}.ops.fct_trips_stream "
            f"on table {db}.marts.fct_trips"
        )

        # Um stream novo começa vazio. O stream do Snowflake não grava UPDATE que
        # não muda valor (`set col = col` fica de fora): então o lab altera o
        # boolean de verdade, mede e desfaz o flip no finally — o estado final é
        # o que o dbt deixou.
        cur.execute(
            f"update {db}.marts.fct_trips set is_valid_trip = not is_valid_trip "
            f"where {CLUSTER_FILTER}"
        )
        print(f"  flip: {cur.rowcount:,} linhas alteradas (revertidas depois)")

        print("mudanças pendentes no stream")
        _show(
            cur,
            f"""
            select metadata$action, metadata$isupdate, count(*) as linhas
            from {db}.ops.fct_trips_stream
            group by 1, 2
            order by 1, 2
            """,
        )

        loaded = 0
        try:
            cur.execute(
                f"""
                create or replace task {db}.ops.load_trips_changes
                    warehouse = {warehouse()}
                    schedule = 'USING CRON 0 * * * * UTC'
                    when system$stream_has_data('{stream}')
                as
                    insert into {db}.ops.trips_changes
                    select trip_id,
                           pickup_at,
                           dropoff_at,
                           pickup_zone_id,
                           total_amount,
                           is_valid_trip,
                           metadata$action,
                           metadata$isupdate,
                           current_timestamp()
                    from {db}.ops.fct_trips_stream
                    where metadata$action in ('INSERT', 'DELETE')
                """
            )
            cur.execute(f"execute task {db}.ops.load_trips_changes")

            # A task é assíncrona: espera a primeira linha chegar.
            deadline = time.time() + 120
            while time.time() < deadline:
                loaded = _scalar(cur, f"select count(*) from {db}.ops.trips_changes")
                if loaded:
                    break
                time.sleep(5)
        finally:
            cur.execute(
                f"update {db}.marts.fct_trips set is_valid_trip = not is_valid_trip "
                f"where {CLUSTER_FILTER}"
            )
            reverted = cur.rowcount

        # Consome também o lote do revert, para o stream ficar limpo.
        cur.execute(f"execute task {db}.ops.load_trips_changes")
        deadline = time.time() + 120
        while time.time() < deadline:
            has_data = _scalar(cur, f"select system$stream_has_data('{stream}')")
            if not has_data:
                break
            time.sleep(5)

        has_data = _scalar(cur, f"select system$stream_has_data('{stream}')")
        print(f"  flip revertido: {reverted:,} linhas | 1ª execução da task: {loaded:,} linhas")
        print(f"  stream ainda tem dados pendentes: {has_data}")
        print("  (task fica suspensa de propósito: o cron é o agendamento real; "
              "o lab usa EXECUTE TASK)")
        _show(
            cur,
            f"""
            select change_type, change_is_update, count(*) as linhas
            from {db}.ops.trips_changes
            group by 1, 2
            order by 1, 2
            """,
        )


# --------------------------------------------------------------------------
# Time travel: clone zero-copy, delete e restauração por BEFORE (STATEMENT).
# --------------------------------------------------------------------------


def lab_time_travel(conn) -> None:
    db = database()
    with conn.cursor() as cur:
        before = _scalar(cur, f"select count(*) from {db}.marts.agg_daily_demand")
        cur.execute(
            f"create or replace transient table {db}.ops.agg_daily_demand_clone "
            f"clone {db}.marts.agg_daily_demand"
        )

        cur.execute(
            f"delete from {db}.marts.agg_daily_demand where trip_date >= '2024-01-31'"
        )
        delete_id = cur.sfqid
        after = _scalar(cur, f"select count(*) from {db}.marts.agg_daily_demand")

        # Estado da tabela imediatamente antes do DELETE.
        past = _scalar(
            cur,
            f"select count(*) from {db}.marts.agg_daily_demand "
            f"before (statement => '{delete_id}')",
        )

        cur.execute(
            f"""
            insert into {db}.marts.agg_daily_demand
            select * from {db}.marts.agg_daily_demand
            before (statement => '{delete_id}')
            where trip_date >= '2024-01-31'
            """
        )
        restored = _scalar(cur, f"select count(*) from {db}.marts.agg_daily_demand")
        clone_rows = _scalar(cur, f"select count(*) from {db}.ops.agg_daily_demand_clone")

        print(f"  agg_daily_demand antes do delete: {before:,} linhas")
        print(f"  depois do delete:                 {after:,} linhas")
        print(f"  via BEFORE (STATEMENT):           {past:,} linhas")
        print(f"  depois da restauração:            {restored:,} linhas")
        print(f"  clone zero-copy:                  {clone_rows:,} linhas")
        print(f"  query id do delete: {delete_id}")


# --------------------------------------------------------------------------
# Dynamic Table: mesmo agregado do mart, mas declarativo com target lag.
# --------------------------------------------------------------------------


def lab_dynamic_table(conn) -> None:
    db = database()
    with conn.cursor() as cur:
        cur.execute(f"alter table {db}.marts.fct_trips set change_tracking = true")
        started = time.perf_counter()
        cur.execute(
            f"""
            create or replace dynamic table {db}.marts.dt_demand_daily
                target_lag = '1 hour'
                warehouse = {warehouse()}
            as
                select pickup_borough,
                       pickup_at::date as trip_date,
                       count(*) as trips,
                       sum(total_amount) as revenue
                from {db}.marts.fct_trips
                where is_valid_trip
                group by 1, 2
            """
        )
        elapsed = time.perf_counter() - started
        rows = _scalar(cur, f"select count(*) from {db}.marts.dt_demand_daily")

        print(f"  dt_demand_daily: {rows:,} linhas, refresh inicial em {elapsed:.1f}s")
        _show(
            cur,
            f"show dynamic tables like 'DT_DEMAND_DAILY' in schema {db}.marts",
        )
        print("  (consultar colunas name / scheduling_state / target_lag acima)")


# --------------------------------------------------------------------------
# Governança: clone com CTAS, masking policy, tag e row access policy.
# --------------------------------------------------------------------------


def lab_governance(conn) -> None:
    db = database()
    analyst = "TLC_ANALYST"
    with conn.cursor() as cur:
        user = _scalar(cur, "select current_user()")
        admin_role = _scalar(cur, "select current_role()")
        cur.execute(f"create role if not exists {analyst}")
        # nome do usuario da sessao e um identificador quoted (minuscúlo): precisa de aspas duplas
        cur.execute(f'grant role {analyst} to user "{user}"')
        cur.execute(f"grant usage on warehouse {warehouse()} to role {analyst}")
        cur.execute(f"grant usage on database {db} to role {analyst}")

        cur.execute(f"create schema if not exists {db}.secure")
        cur.execute(f"grant usage on schema {db}.secure to role {analyst}")

        # Tabela materializada com tipos explícitos: a política de mascaramento
        # exige que o tipo do argumento case com o da coluna.
        cur.execute(
            f"""
            create or replace table {db}.secure.trips as
            select trip_id,
                   pickup_at,
                   pickup_borough,
                   pickup_zone,
                   cast(total_amount as number(12,2)) as total_amount,
                   cast(tip_amount as number(12,2)) as tip_amount,
                   is_valid_trip
            from {db}.marts.fct_trips
            """
        )
        cur.execute(f"grant select on table {db}.secure.trips to role {analyst}")

        cur.execute(
            f"""
            create or replace masking policy {db}.secure.mask_money
                as (val number(12,2)) returns number(12,2) ->
                case when current_role() = '{analyst}' then null else val end
            """
        )
        cur.execute(
            f"alter table {db}.secure.trips modify column total_amount "
            f"set masking policy {db}.secure.mask_money"
        )

        cur.execute(
            f"""
            create or replace row access policy {db}.secure.borough_access
                as (borough varchar) returns boolean ->
                current_role() <> '{analyst}' or borough = 'Manhattan'
            """
        )
        cur.execute(
            f"alter table {db}.secure.trips add row access policy "
            f"{db}.secure.borough_access on (pickup_borough)"
        )

        cur.execute(f"create tag if not exists {db}.secure.data_domain")
        cur.execute(
            f"alter table {db}.marts.fct_trips "
            f"set tag {db}.secure.data_domain = 'taxi-trips'"
        )

        cur.execute(f"use role {admin_role}")
        admin_rows = _scalar(cur, f"select count(*) from {db}.secure.trips")
        admin_sum = _scalar(cur, f"select sum(total_amount) from {db}.secure.trips")

        cur.execute(f"use role {analyst}")
        analyst_rows = _scalar(cur, f"select count(*) from {db}.secure.trips")
        analyst_sum = _scalar(cur, f"select sum(total_amount) from {db}.secure.trips")

        cur.execute(f"use role {admin_role}")

        print(f"  {admin_role}: {admin_rows:,} linhas, soma {admin_sum}")
        print(f"  {analyst}:   {analyst_rows:,} linhas, soma {analyst_sum} (mascarada)")
        print("  (row access reduz as linhas a Manhattan; masking devolve NULL "
              "para total_amount)")
        print(f"  tag data_domain aplicada em {db}.marts.fct_trips")


LABS = {
    "cost": lab_cost,
    "cluster": lab_cluster,
    "cdc": lab_cdc,
    "time-travel": lab_time_travel,
    "dynamic-table": lab_dynamic_table,
    "governance": lab_governance,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lab", choices=sorted(LABS))
    args = parser.parse_args()

    conn = connect()
    try:
        LABS[args.lab](conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
