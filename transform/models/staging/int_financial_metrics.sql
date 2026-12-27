-- One value per (company, fiscal period, metric): the highest-priority concept that has a value.
-- Ties on the same concept (two period starts for one period end) go to the latest filing.
-- A revenue candidate smaller than the period's gross profit or operating income can't be its
-- revenue (P&G's FY2013 `Revenues` fact is $29.2B against $80.1B of net sales), so it
-- ranks after the candidates that pass. If none pass, assert_financials_sane still fails (D-049).
with facts as (
    select
        f.cik,
        f.fiscal_year,
        f.fiscal_period,
        m.metric,
        m.priority,
        f.value,
        f.concept,
        f.accession_no,
        f.filed_at
    from {{ ref('stg_financial_facts') }} f
    join {{ ref('concept_map') }} m on m.concept = f.concept
),

-- The floor: reported gross profit, operating income, or gross profit as fct_financials derives
-- it (net sales minus cost of sales) when it isn't reported.
floors as (
    select
        cik,
        fiscal_year,
        fiscal_period,
        greatest(
            max(value) filter (where metric in ('gross_profit', 'operating_income')),
            max(value) filter (where metric = 'sales_revenue')
                - max(value) filter (where metric = 'cost_of_revenue')
        ) as floor_value
    from facts
    group by cik, fiscal_year, fiscal_period
),

ranked as (
    select
        facts.*,
        row_number() over (
            partition by facts.cik, facts.fiscal_year, facts.fiscal_period, facts.metric
            order by
                (facts.metric in ('revenue', 'sales_revenue')
                    and facts.value < coalesce(fl.floor_value, facts.value)),
                facts.priority,
                facts.filed_at desc,
                facts.accession_no desc
        ) as rn
    from facts
    left join floors fl
        on fl.cik = facts.cik
        and fl.fiscal_year = facts.fiscal_year
        and fl.fiscal_period = facts.fiscal_period
)

select cik, fiscal_year, fiscal_period, metric, value, concept, accession_no, filed_at
from ranked
where rn = 1
