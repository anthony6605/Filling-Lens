{#- Fails when a model built in the audit target has more than `max_shrink` (default 20%)
    fewer rows than the published copy it would replace. A sudden drop usually means a broken
    load, not a real change. Passes when there is no published copy yet, and in normal runs. -#}
{% test max_shrink(model, published_schema, max_shrink=0.2) %}
{%- set published = none -%}
{%- if execute and target.name == 'audit' -%}
    {%- set published = adapter.get_relation(
        database=model.database, schema=published_schema, identifier=model.identifier) -%}
{%- endif -%}
{%- if published is none %}
select 1 as new_rows, 1 as published_rows where false
{%- else %}
select new_rows, published_rows
from (
    select (select count(*) from {{ model }}) as new_rows,
           (select count(*) from {{ published }}) as published_rows
) counts
where new_rows < published_rows * (1 - {{ max_shrink }})
{%- endif %}
{% endtest %}
