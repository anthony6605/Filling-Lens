-- One value per (company, fiscal period, metric): the highest-priority concept that has a value.
-- Ties on the same concept (two period starts for one period end) go to the latest filing.
with ranked as (
    select
        f.cik,
        f.fiscal_year,
        f.fiscal_period,
        m.metric,
        f.value,
        f.concept,
        f.accession_no,
        f.filed_at,
        row_number() over (
            partition by f.cik, f.fiscal_year, f.fiscal_period, m.metric
            order by m.priority, f.filed_at desc, f.accession_no desc
        ) as rn
    from {{ ref('stg_financial_facts') }} f
    join {{ ref('concept_map') }} m on m.concept = f.concept
)
select cik, fiscal_year, fiscal_period, metric, value, concept, accession_no, filed_at
from ranked
where rn = 1
