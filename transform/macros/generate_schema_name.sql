{#- Where dbt builds each node.

    - Normal runs (target `dev`): the configured schema as is (gold, ref), not dbt's default
      <target>_<custom>. FilingLens has one database per environment, so names never collide.
    - Write-Audit-Publish (target `audit`, see filinglens.transform.dbt_wap): every model and
      seed is built into the `audit` schema and tested there; only when all tests pass are the
      relations moved into gold/ref, in one transaction.
    - Snapshots always stay in `ref`: their SCD2 history lives in that table, so they are never
      rebuilt elsewhere. -#}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if node.resource_type == 'snapshot' or target.name != 'audit' -%}
        {{ (custom_schema_name or target.schema) | trim }}
    {%- else -%}
        audit
    {%- endif -%}
{%- endmacro %}
