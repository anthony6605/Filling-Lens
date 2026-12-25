-- One row per 10-K that has a previous 10-K to compare with: what changed in its sections,
-- its risk factors and its key numbers, plus the LLM report when one passed the guard.
-- Everything here was computed by code (filinglens.changes); the report only explains it.

with section_totals as (
    select
        fc.accession_no,
        count(*) filter (
            where (s.value ->> 'added')::int + (s.value ->> 'removed')::int
                + (s.value ->> 'rewritten')::int > 0
        ) as sections_changed,
        sum((s.value ->> 'added')::int) as paragraphs_added,
        sum((s.value ->> 'removed')::int) as paragraphs_removed,
        sum((s.value ->> 'rewritten')::int) as paragraphs_rewritten,
        sum((s.value ->> 'same')::int) as paragraphs_unchanged
    from {{ source('silver', 'filing_changes') }} fc
    cross join lateral jsonb_each(fc.section_stats) s
    group by fc.accession_no
),

risk_totals as (
    select
        rc.accession_no,
        count(*) filter (where rc.change_type = 'new') as new_risk_count,
        count(*) filter (where rc.change_type = 'removed') as removed_risk_count,
        count(*) filter (where rc.change_type = 'rewritten') as rewritten_risk_count,
        count(*) filter (where rc.change_type = 'unchanged') as unchanged_risk_count,
        array_agg(cur.title order by cur.ordinal) filter (where rc.change_type = 'new')
            as new_risk_titles,
        array_agg(pr.title order by pr.ordinal) filter (where rc.change_type = 'removed')
            as removed_risk_titles
    from {{ source('silver', 'risk_changes') }} rc
    left join {{ source('silver', 'risk_factors') }} cur on cur.risk_id = rc.risk_id
    left join {{ source('silver', 'risk_factors') }} pr on pr.risk_id = rc.prior_risk_id
    group by rc.accession_no
),

moves as (
    select
        accession_no,
        count(*) as number_move_count,
        jsonb_agg(
            jsonb_build_object(
                'metric', metric, 'label', label, 'value', round(value, 2),
                'prior_value', round(prior_value, 2), 'change_pp', round(change, 2),
                'fact_refs', fact_refs
            ) order by abs(change) desc
        ) as number_moves
    from {{ source('silver', 'number_moves') }}
    group by accession_no
)

select
    fc.accession_no,
    fc.ticker,
    co.company_name,
    fc.cik,
    fc.fiscal_year,
    fc.prior_accession_no,
    fc.prior_fiscal_year,
    m.form,
    m.filed_at,
    m.report_date,
    fc.section_stats,
    coalesce(st.sections_changed, 0) as sections_changed,
    coalesce(st.paragraphs_added, 0) as paragraphs_added,
    coalesce(st.paragraphs_removed, 0) as paragraphs_removed,
    coalesce(st.paragraphs_rewritten, 0) as paragraphs_rewritten,
    coalesce(st.paragraphs_unchanged, 0) as paragraphs_unchanged,
    coalesce(rt.new_risk_count, 0) as new_risk_count,
    coalesce(rt.removed_risk_count, 0) as removed_risk_count,
    coalesce(rt.rewritten_risk_count, 0) as rewritten_risk_count,
    coalesce(rt.unchanged_risk_count, 0) as unchanged_risk_count,
    coalesce(rt.new_risk_titles, '{}') as new_risk_titles,
    coalesce(rt.removed_risk_titles, '{}') as removed_risk_titles,
    coalesce(mv.number_move_count, 0) as number_move_count,
    coalesce(mv.number_moves, '[]'::jsonb) as number_moves,
    cr.report,
    cr.citations as report_citations,
    cr.accession_no is not null as has_report,
    cr.published_at as report_published_at,
    fc.detector_version,
    fc.detected_at
from {{ source('silver', 'filing_changes') }} fc
join {{ source('bronze', 'filing_manifest') }} m on m.accession_no = fc.accession_no
left join section_totals st on st.accession_no = fc.accession_no
left join risk_totals rt on rt.accession_no = fc.accession_no
left join moves mv on mv.accession_no = fc.accession_no
left join {{ source('silver', 'change_reports') }} cr on cr.accession_no = fc.accession_no
left join (
    select ticker, name as company_name from {{ ref('company') }}
    where is_current and role = 'current'
) co on co.ticker = fc.ticker
