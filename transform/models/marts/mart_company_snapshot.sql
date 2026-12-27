-- One row per company: latest annual numbers, latest risk profile and latest what-changed
-- 10-K. Filing dates for 8-Ks/10-Qs and recent alerts change between dbt runs, so the API adds
-- those live from bronze.filing_manifest and ops.alerts (see docs/DECISIONS.md, D-037).

with companies as (
    select cik, ticker, name as company_name, fiscal_year_end
    from {{ source('silver', 'companies') }}
    where role = 'current'
),

fin as (
    select distinct on (ticker)
        ticker, fiscal_year, period_end, revenue, gross_profit, operating_income, net_income,
        gross_margin, operating_margin, net_margin, revenue_growth_yoy
    from {{ ref('fct_financials_annual') }}
    where revenue is not null
    order by ticker, fiscal_year desc
),

risk as (
    select distinct on (ticker)
        ticker, fiscal_year, risk_count, new_risk_count, removed_risk_count
    from {{ ref('fct_risk_profile') }}
    order by ticker, fiscal_year desc
),

latest_10k as (
    select distinct on (ticker)
        ticker, accession_no, fiscal_year, filed_at, has_report
    from {{ ref('mart_filing_changes') }}
    order by ticker, fiscal_year desc, filed_at desc
)

select
    c.ticker,
    c.company_name,
    c.cik,
    c.fiscal_year_end,
    fin.fiscal_year as financials_fiscal_year,
    fin.period_end as financials_period_end,
    fin.revenue,
    fin.gross_profit,
    fin.operating_income,
    fin.net_income,
    fin.gross_margin,
    fin.operating_margin,
    fin.net_margin,
    fin.revenue_growth_yoy,
    risk.fiscal_year as risk_fiscal_year,
    risk.risk_count,
    risk.new_risk_count,
    risk.removed_risk_count,
    l.accession_no as latest_10k_accession_no,
    l.fiscal_year as latest_10k_fiscal_year,
    l.filed_at as latest_10k_filed_at,
    coalesce(l.has_report, false) as latest_10k_has_report
from companies c
left join fin on fin.ticker = c.ticker
left join risk on risk.ticker = c.ticker
left join latest_10k l on l.ticker = c.ticker
