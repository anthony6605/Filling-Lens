-- Accounting identities and ranges that must hold if the concept mapping is right.
select cik, fiscal_year, fiscal_period, 'gross profit above revenue' as problem
from {{ ref('fct_financials') }}
where gross_profit > revenue
union all
-- (net margin can legitimately pass 100%: J&J's Q3 2023 included the Kenvue separation gain)
select cik, fiscal_year, fiscal_period, 'operating income above revenue'
from {{ ref('fct_financials') }}
where operating_income > revenue
union all
select cik, fiscal_year, fiscal_period, 'quarter revenue above its fiscal year'
from {{ ref('fct_financials') }} q
where q.fiscal_period <> 'FY'
  and q.revenue > (select y.revenue from {{ ref('fct_financials') }} y
                   where y.cik = q.cik and y.fiscal_year = q.fiscal_year and y.fiscal_period = 'FY')
