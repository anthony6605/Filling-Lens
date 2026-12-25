-- Duration facts in USD for a full fiscal year or quarter: the inputs of income-statement metrics.
select
    cik,
    concept,
    value,
    fiscal_year,
    fiscal_period,
    period_start,
    period_end,
    accession_no,
    filed_at
from {{ source('silver', 'financial_facts') }}
where unit = 'USD'
  and not is_instant
  and fiscal_period in ('FY', 'Q1', 'Q2', 'Q3')
