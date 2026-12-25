-- SCD2: exactly one current row per CIK.
select cik, count(*) filter (where is_current) as current_rows
from {{ ref('company') }}
group by cik
having count(*) filter (where is_current) <> 1
