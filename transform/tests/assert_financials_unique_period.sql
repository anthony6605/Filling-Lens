-- One row per company and fiscal period.
select cik, fiscal_year, fiscal_period, count(*) as n
from {{ ref('fct_financials') }}
group by 1, 2, 3
having count(*) > 1
