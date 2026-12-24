-- Macros de portabilidade entre Postgres (dev e CI) e Snowflake (alvo de nuvem).
--
-- Os modelos usavam SQL de Postgres em três pontos que não têm equivalente direto
-- no Snowflake. O dispatch escolhe a implementação por adapter, então o mesmo
-- modelo roda nos dois bancos sem `if target.type` espalhado pelo SQL.
--
-- O quarto ponto (arredondamento de double) não precisa de macro: `round` do
-- Postgres não aceita double, e no Snowflake `::numeric` sem precisão vira
-- NUMBER(38,0) — arredondaria a média para inteiro. O mínimo comum aos dois é
-- `::decimal(18,4)`, que os modelos usam explicitamente.

{% macro epoch_seconds(start_ts, end_ts) -%}
    {{ return(adapter.dispatch('epoch_seconds', 'tlc')(start_ts, end_ts)) }}
{%- endmacro %}

{% macro default__epoch_seconds(start_ts, end_ts) -%}
    extract(epoch from ({{ end_ts }} - {{ start_ts }}))
{%- endmacro %}

{% macro snowflake__epoch_seconds(start_ts, end_ts) -%}
    datediff(second, {{ start_ts }}, {{ end_ts }})
{%- endmacro %}

{% macro regex_extract(column, pattern) -%}
    {{ return(adapter.dispatch('regex_extract', 'tlc')(column, pattern)) }}
{%- endmacro %}

{% macro default__regex_extract(column, pattern) -%}
    substring({{ column }} from '{{ pattern }}')
{%- endmacro %}

-- `e` = extrai o grupo em vez do match inteiro; é o mesmo comportamento do
-- `substring(x from '(grupo)')` do Postgres.
{% macro snowflake__regex_extract(column, pattern) -%}
    regexp_substr({{ column }}, '{{ pattern }}', 1, 1, 'e', 1)
{%- endmacro %}

{% macro to_text(expression) -%}
    {{ return(adapter.dispatch('to_text', 'tlc')(expression)) }}
{%- endmacro %}

{% macro default__to_text(expression) -%}
    cast({{ expression }} as text)
{%- endmacro %}

{% macro snowflake__to_text(expression) -%}
    to_varchar({{ expression }})
{%- endmacro %}
