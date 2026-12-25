-- Income-statement metrics per company and fiscal period (FY, Q1-Q3), from XBRL facts only.
--   margins are fractions of total revenue (0.456 = 45.6%)
--   *_change_pp are year-over-year changes in percentage points (1.2 = +1.2 points)
--   revenue_growth_yoy is a fraction (0.18 = +18%), against the same period a year earlier
-- Gross profit is the reported value, or net sales minus cost of sales when a company doesn't
-- report it (gross_profit_is_derived). Metrics a company doesn't report stay NULL: no guessing.
with metrics as (
    select * from {{ ref('int_financial_metrics') }}
),

pivoted as (
    select
        cik,
        fiscal_year,
        fiscal_period,
        max(value) filter (where metric = 'revenue')          as revenue,
        max(value) filter (where metric = 'sales_revenue')    as sales_revenue,
        max(value) filter (where metric = 'cost_of_revenue')  as cost_of_revenue,
        max(value) filter (where metric = 'gross_profit')     as gross_profit_reported,
        max(value) filter (where metric = 'operating_income') as operating_income,
        max(value) filter (where metric = 'net_income')       as net_income,
        jsonb_object_agg(
            metric,
            jsonb_build_object('concept', concept, 'accession_no', accession_no, 'filed_at', filed_at)
        ) as lineage
    from metrics
    group by cik, fiscal_year, fiscal_period
),

with_gross as (
    select
        p.*,
        coalesce(gross_profit_reported, sales_revenue - cost_of_revenue) as gross_profit,
        (gross_profit_reported is null
            and sales_revenue is not null and cost_of_revenue is not null) as gross_profit_is_derived
    from pivoted p
    where revenue is not null and revenue > 0
),

with_margins as (
    select
        g.*,
        round(gross_profit / revenue, 6)     as gross_margin,
        round(operating_income / revenue, 6) as operating_margin,
        round(net_income / revenue, 6)       as net_margin
    from with_gross g
),

with_prior as (
    select
        m.*,
        lag(fiscal_year)      over w as prior_fiscal_year,
        lag(revenue)          over w as prior_revenue,
        lag(net_income)       over w as prior_net_income,
        lag(gross_margin)     over w as prior_gross_margin,
        lag(operating_margin) over w as prior_operating_margin,
        lag(net_margin)       over w as prior_net_margin
    from with_margins m
    window w as (partition by cik, fiscal_period order by fiscal_year)
),

final as (
    select
        p.cik,
        c.ticker,
        c.name as company_name,
        p.fiscal_year,
        p.fiscal_period,
        k.period_start,
        k.period_end,
        p.revenue,
        p.cost_of_revenue,
        p.gross_profit,
        p.gross_profit_is_derived,
        p.operating_income,
        p.net_income,
        p.gross_margin,
        p.operating_margin,
        p.net_margin,
        case when p.prior_fiscal_year = p.fiscal_year - 1
             then round((p.revenue - p.prior_revenue) / nullif(p.prior_revenue, 0), 6) end
            as revenue_growth_yoy,
        case when p.prior_fiscal_year = p.fiscal_year - 1 and p.prior_net_income > 0
             then round((p.net_income - p.prior_net_income) / p.prior_net_income, 6) end
            as net_income_growth_yoy,
        case when p.prior_fiscal_year = p.fiscal_year - 1
             then round((p.gross_margin - p.prior_gross_margin) * 100, 4) end
            as gross_margin_change_pp,
        case when p.prior_fiscal_year = p.fiscal_year - 1
             then round((p.operating_margin - p.prior_operating_margin) * 100, 4) end
            as operating_margin_change_pp,
        case when p.prior_fiscal_year = p.fiscal_year - 1
             then round((p.net_margin - p.prior_net_margin) * 100, 4) end
            as net_margin_change_pp,
        p.lineage
    from with_prior p
    left join {{ ref('company') }} c
        on c.cik = p.cik and c.is_current
    left join {{ source('ref', 'fiscal_calendar') }} k
        on k.cik = p.cik and k.fiscal_year = p.fiscal_year and k.fiscal_period = p.fiscal_period
)

select * from final
