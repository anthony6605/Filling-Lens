-- Fiscal-year rows only, with a date per fiscal year for the semantic layer's time dimension
-- (fiscal_year_date = January 1 of the fiscal year's name: FY2026 -> 2026-01-01). Period end
-- dates can't serve: J&J's FY2022 and FY2023 both end in calendar 2023.
select
    {{ dbt.concat(["cik", "'-'", "fiscal_year"]) }} as company_fiscal_year,
    make_date(fiscal_year, 1, 1) as fiscal_year_date,
    *
from {{ ref('fct_financials') }}
where fiscal_period = 'FY'
