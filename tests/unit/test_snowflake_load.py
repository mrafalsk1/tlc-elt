"""Testes de unidade para scripts/snowflake_load.py.

Não dependem de conexão com o Snowflake: cobrem o mapeamento de tipos do Parquet,
a montagem do COPY INTO e a leitura do schema do arquivo.
"""

import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import snowflake_load  # noqa: E402


def test_money_columns_have_fixed_scale():
    """Coluna monetária não pode virar double: a reconciliação soma esses valores."""
    assert snowflake_load.snowflake_type(pa.field("total_amount", pa.float64())) == (
        "NUMBER(12,2)"
    )
    assert snowflake_load.snowflake_type(pa.field("tip_amount", pa.float64())) == (
        "NUMBER(12,2)"
    )


def test_timestamp_and_types_map():
    """Timestamp sem fuso vira TIMESTAMP_NTZ; inteiro e texto seguem o padrão."""
    assert (
        snowflake_load.snowflake_type(
            pa.field("tpep_pickup_datetime", pa.timestamp("us"))
        )
        == "TIMESTAMP_NTZ(6)"
    )
    assert snowflake_load.snowflake_type(pa.field("VendorID", pa.int64())) == (
        "NUMBER(38,0)"
    )
    assert snowflake_load.snowflake_type(pa.field("store_and_fwd_flag", pa.string())) == (
        "VARCHAR"
    )


def test_unsupported_type_aborts():
    """Tipo sem mapeamento deve abortar em vez de gravar nulo silencioso."""
    with pytest.raises(SystemExit, match="tipo sem mapeamento"):
        snowflake_load.snowflake_type(pa.field("binario", pa.binary()))


def test_copy_sql_maps_by_column_name():
    """COPY INTO precisa citar a coluna de origem e preencher os campos de auditoria."""
    columns = [
        ("VendorID", "vendorid", "NUMBER(38,0)"),
        ("total_amount", "total_amount", "NUMBER(12,2)"),
    ]
    sql = snowflake_load.copy_sql("TLC", "yellow_tripdata_2024-01.parquet", columns)

    assert '$1:"VendorID"::NUMBER(38,0)' in sql
    assert '$1:"total_amount"::NUMBER(12,2)' in sql
    assert "current_timestamp()" in sql
    assert "metadata$filename" in sql
    assert "@TLC.RAW.LANDING/yellow_tripdata_2024-01.parquet" in sql
    assert "force = true" in sql


def test_copy_sql_uses_epoch_scale_for_timestamp():
    """Parquet timestamp chega ao Variant como epoch na unidade do arquivo (us)."""
    columns = [("tpep_pickup_datetime", "tpep_pickup_datetime", "TIMESTAMP_NTZ(6)")]
    sql = snowflake_load.copy_sql("TLC", "yellow_tripdata_2024-01.parquet", columns)

    assert 'TO_TIMESTAMP_NTZ($1:"tpep_pickup_datetime"::NUMBER, 6)' in sql


def test_parquet_columns_follow_file_schema(tmp_path):
    """A ordem e os nomes de destino vêm do próprio Parquet, não de lista fixa."""
    table = pa.table(
        {
            "VendorID": [1],
            "PULocationID": [2],
            "trip_distance": [1.5],
        }
    )
    path = tmp_path / "sample.parquet"
    pq.write_table(table, path)

    columns = snowflake_load.parquet_columns(path)

    assert [dest for _, dest, _ in columns] == [
        "vendorid",
        "pulocationid",
        "trip_distance",
    ]
    assert [sf_type for _, _, sf_type in columns] == [
        "NUMBER(38,0)",
        "NUMBER(38,0)",
        "FLOAT",
    ]
