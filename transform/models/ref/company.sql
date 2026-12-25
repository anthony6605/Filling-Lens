-- ref.company: SCD2 company history with an is_current flag (from the company_snapshot).
select
    cik,
    ticker,
    name,
    sic,
    fiscal_year_end,
    role,
    successor_cik,
    former_names,
    valid_from,
    valid_to,
    valid_to is null as is_current
from {{ ref('company_snapshot') }}
