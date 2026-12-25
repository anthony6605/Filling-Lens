{#- Use the configured schema name as is (gold, ref), not dbt's default <target>_<custom>.
    FilingLens has one database per environment, so names never collide. -#}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ (custom_schema_name or target.schema) | trim }}
{%- endmacro %}
