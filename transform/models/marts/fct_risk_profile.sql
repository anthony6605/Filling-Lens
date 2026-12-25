-- Risk factors per company and fiscal year (one row per published 10-K): counts by category,
-- plus new / removed / rewritten counts versus the previous 10-K. The change counts are NULL
-- for a company's oldest loaded 10-K, which has nothing to be compared with.
{%- set categories = ['macro', 'competition', 'regulatory', 'legal', 'supply_chain',
                      'cyber', 'financial', 'operational', 'esg', 'other'] %}

with risks as (
    select r.accession_no, r.cik, c.ticker, r.fiscal_year, r.category
    from {{ source('silver', 'risk_factors') }} r
    join {{ source('silver', 'companies') }} c on c.cik = r.cik
    where r.fiscal_year is not null
),

by_filing as (
    select
        accession_no,
        min(cik) as cik,
        min(ticker) as ticker,
        min(fiscal_year) as fiscal_year,
        count(*) as risk_count
        {%- for c in categories %},
        count(*) filter (where category = '{{ c }}') as {{ c }}_risks
        {%- endfor %}
    from risks
    group by accession_no
),

changes as (
    select
        accession_no,
        count(*) filter (where change_type = 'new') as new_risk_count,
        count(*) filter (where change_type = 'removed') as removed_risk_count,
        count(*) filter (where change_type = 'rewritten') as rewritten_risk_count
    from {{ source('silver', 'risk_changes') }}
    group by accession_no
),

current_company as (
    select ticker, name as company_name
    from {{ ref('company') }}
    where is_current and role = 'current'
)

select
    {{ dbt.concat(["f.ticker", "'-'", "f.fiscal_year"]) }} as company_risk_year,
    f.ticker,
    cc.company_name,
    f.cik,
    f.fiscal_year,
    make_date(f.fiscal_year, 1, 1) as fiscal_year_date,
    f.accession_no,
    f.risk_count,
    {%- for c in categories %}
    f.{{ c }}_risks,
    {%- endfor %}
    ch.new_risk_count,
    ch.removed_risk_count,
    ch.rewritten_risk_count
from by_filing f
left join changes ch on ch.accession_no = f.accession_no
left join current_company cc on cc.ticker = f.ticker
