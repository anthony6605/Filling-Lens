"""FilingLens dashboard (Streamlit, port 8502): Ask, Company, What changed.

Every number and text on screen comes from the FilingLens API (API_URL); the dashboard never
reads the database. Only the Ask tab calls Claude (through POST /ask).
"""

from __future__ import annotations

import re

import altair as alt
import pandas as pd
import streamlit as st

from filinglens import __version__
from filinglens.product.ui import Api, ApiError, cut, growth, linkify, pct, pp, usd

CHANGE_NAMES = {
    "stat": "section statistics",
    "new": "new risk factor",
    "removed": "removed",
    "rewritten": "rewritten",
    "added": "added paragraph",
}

# Reference data-viz palette, categorical slots 1-3 (validated as a set, all pairs) and the
# single sequential hue for magnitudes.
SERIES = ["#257de0", "#f47230", "#00b894"]
MAGNITUDE = "#257de0"
CHANGE_LABELS = {"new": "New", "rewritten": "Rewritten", "unchanged": "Unchanged", None: "—"}

st.set_page_config(page_title="FilingLens", page_icon=":page_facing_up:", layout="wide")


@st.cache_resource
def api() -> Api:
    return Api()


@st.cache_data(ttl=300, show_spinner=False)
def get(path: str, **params):
    return api().get(path, **params)


def show_error(e: Exception) -> None:
    if isinstance(e, ApiError):
        st.error(f"The API returned an error ({e.status}): {e.detail}")
    else:
        st.error(f"Can't reach the FilingLens API at {api().base_url}: {type(e).__name__}")


st.title("FilingLens")
st.caption(f"AI copilot over SEC filings · v{__version__}")

try:
    companies = get("/companies")
except Exception as e:  # the API is down or not migrated yet
    show_error(e)
    st.stop()
by_ticker = {c["ticker"]: c for c in companies}
tickers = list(by_ticker)


def smaller_headings(markdown: str) -> str:
    """Report headings (## ...) render as small headings inside the report box."""
    return re.sub(r"^#{1,3} ", "#### ", markdown, flags=re.M)


def company_label(t: str) -> str:
    return f"{t} · {by_ticker[t]['name']}"


ask_tab, company_tab, changes_tab, lineage_tab = st.tabs(
    ["Ask", "Company", "What changed", "Lineage"]
)


# =============================================================================== Ask
def render_answer(res: dict) -> None:
    verified = res["verified"]
    if res["route"] in ("out_of_scope", "needs_company", "no_data"):
        st.info(res["answer"])
    else:
        if verified:
            st.success("Verified: every number matches SQL and every citation exists.", icon="✅")
        else:
            st.warning("Unverified: the answer failed the guard after a retry.", icon="⚠️")
            for err in res["guard_errors"]:
                st.caption(f"• {err}")
        urls = {c["ref"]: c["sec_url"] for c in res["citations"]}
        st.markdown(linkify(res["answer"], urls))
    st.caption(
        f"Route: {res['route']} · companies: {', '.join(res['companies']) or '—'} · "
        f"fiscal years: {', '.join(map(str, res['fiscal_years'])) or '—'} · "
        f"{res['llm_calls']} Claude call(s), ${res['cost_usd']:.4f} · {res['latency_ms']} ms"
    )
    if res["numbers"]:
        st.markdown("**Numbers given to the model (from SQL)**")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Ref": n["ref"],
                        "Company": n["ticker"],
                        "Metric": n["label"],
                        "Fiscal year": n["fiscal_year"],
                        "Value": n["display"],
                        "Period": n["period"],
                        "Source": n["sec_url"],
                    }
                    for n in res["numbers"]
                ]
            ),
            hide_index=True,
            width="stretch",
            column_config={"Source": st.column_config.LinkColumn(display_text="SEC filing")},
        )
    chunks = [c for c in res["citations"] if c["kind"] == "chunk"]
    if chunks:
        with st.expander(f"Sources ({len(chunks)} filing excerpts)"):
            for c in chunks:
                period = c.get("period") or f"FY{c['fiscal_year']}"
                st.markdown(
                    f"**[{c['ref']}]({c['sec_url']})** {c['ticker']} {c['form'] or ''} "
                    f"{period} · {c['section_title'] or 'Item ' + str(c['item'])}"
                )
                st.caption(cut(c.get("snippet"), 400))
    changes = [c for c in res["citations"] if c["kind"] == "change"]
    if changes:
        with st.expander(f"What changed versus the previous 10-K ({len(changes)} cited)"):
            for c in changes:
                what = CHANGE_NAMES.get(c.get("change"), c.get("change"))
                st.markdown(f"**[{c['ref']}]({c['sec_url']})** {c['ticker']} · {what}")
                st.caption(cut(c.get("snippet"), 400))


def render_feedback(answer_id: str) -> None:
    done = st.session_state.setdefault("feedback_done", {})
    if answer_id in done:
        st.caption(f"Thanks for the feedback ({'👍' if done[answer_id] > 0 else '👎'}).")
        return
    comment = st.text_input("Comment (optional)", key=f"comment-{answer_id}")
    up, down, _ = st.columns([1, 1, 8])
    for col, rating, label in ((up, 1, "👍 Helpful"), (down, -1, "👎 Not helpful")):
        if col.button(label, key=f"fb-{rating}-{answer_id}"):
            try:
                api().post(
                    "/feedback", {"answer_id": answer_id, "rating": rating, "comment": comment}
                )
                done[answer_id] = rating
                st.rerun()
            except Exception as e:
                show_error(e)


with ask_tab:
    st.markdown(
        "Ask about the loaded companies' 10-Ks and reported numbers. Numbers come from SQL, "
        "text from the filings, and every claim is cited."
    )
    with st.form("ask"):
        question = st.text_area(
            "Question",
            placeholder="How did Microsoft's operating margin change over the last 3 fiscal "
            "years, and what did management say about it?",
        )
        pick = st.multiselect(
            "Companies (optional: detected from the question otherwise)",
            tickers,
            format_func=company_label,
        )
        submitted = st.form_submit_button("Ask", type="primary")
    st.caption("Each question makes one to three Claude calls; the cost is shown with the answer.")
    if submitted:
        if len(question.strip()) < 3:
            st.warning("Type a question first.")
        else:
            with st.spinner("Routing, searching the filings and writing a cited answer…"):
                try:
                    st.session_state["answer"] = api().post(
                        "/ask", {"question": question.strip(), "tickers": pick or None}
                    )
                except Exception as e:
                    show_error(e)
    res = st.session_state.get("answer")
    if res:
        st.divider()
        st.markdown(f"**Q:** {res['question']}")
        render_answer(res)
        if res["route"] not in ("out_of_scope", "needs_company", "no_data"):
            render_feedback(res["answer_id"])


# =============================================================================== Company
def line_chart(df: pd.DataFrame, value: str, title: str, fmt: str, axis_title: str):
    """Thin lines with points; legend for >= 2 series; tooltip on every point."""
    series = list(dict.fromkeys(df["Series"]))
    base = alt.Chart(df, title=title).encode(
        x=alt.X("Fiscal year:O", axis=alt.Axis(labelAngle=0)),
        y=alt.Y(f"{value}:Q", title=axis_title, axis=alt.Axis(format=fmt, grid=True)),
        color=alt.Color(
            "Series:N",
            scale=alt.Scale(domain=series, range=SERIES[: len(series)]),
            legend=alt.Legend(orient="top", title=None) if len(series) > 1 else None,
        ),
        tooltip=[
            alt.Tooltip("Series:N"),
            alt.Tooltip("Fiscal year:O"),
            alt.Tooltip("Label:N", title="Value"),
        ],
    )
    chart = base.mark_line(strokeWidth=2) + base.mark_point(size=64, filled=True, opacity=1)
    return chart.properties(height=280).configure_axis(gridOpacity=0.35)


def long_frame(rows: list[dict], fields: dict[str, str], scale: float, fmt) -> pd.DataFrame:
    out = []
    for r in rows:
        for field, label in fields.items():
            v = r.get(field)
            if v is not None:
                out.append(
                    {
                        "Fiscal year": r["fiscal_year"],
                        "Series": label,
                        "Value": v / scale,
                        "Label": fmt(v),
                    }
                )
    return pd.DataFrame(out)


with company_tab:
    ticker = st.selectbox("Company", tickers, format_func=company_label, key="company")
    c = by_ticker[ticker]
    try:
        fin = get(f"/companies/{ticker}/financials")["periods"]
    except Exception as e:
        show_error(e)
        fin = []
    latest = next((r for r in reversed(fin) if r["revenue"] is not None), None)

    cols = st.columns(5)
    if latest:
        fy = latest["fiscal_year"]
        cols[0].metric(
            f"Revenue FY{fy}",
            usd(latest["revenue"]),
            growth(latest["revenue_growth_yoy_pct"]),
            help="Growth versus the prior fiscal year",
        )
        cols[1].metric(
            "Gross margin", pct(latest["gross_margin_pct"]), pp(latest["gross_margin_change_pp"])
        )
        cols[2].metric(
            "Operating margin",
            pct(latest["operating_margin_pct"]),
            pp(latest["operating_margin_change_pp"]),
        )
        cols[3].metric(
            "Net margin", pct(latest["net_margin_pct"]), pp(latest["net_margin_change_pp"])
        )
    r = c["risks"]
    cols[4].metric(
        f"Risk factors FY{r['fiscal_year']}" if r["fiscal_year"] else "Risk factors",
        r["risk_count"] if r["risk_count"] is not None else "n/a",
        f"{r['new_risk_count']} new, {r['removed_risk_count']} removed"
        if r["new_risk_count"] is not None
        else None,
        delta_color="off",
    )
    lf = c["last_filed"]
    fye = c["fiscal_year_end"]
    st.caption(
        f"Last filed: 10-K {lf.get('10-K') or '—'} · 10-Q {lf.get('10-Q') or '—'} · "
        f"8-K {lf.get('8-K') or '—'} · alerts in the last 30 days: {c['alerts_30d']}"
        + (f" · fiscal year ends {fye[:2]}/{fye[2:]} (month/day)" if fye else "")
    )

    if fin:
        years = sorted({row["fiscal_year"] for row in fin})
        n_years = st.slider("Fiscal years shown", 3, len(years), min(10, len(years)), key="years")
        shown = [row for row in fin if row["fiscal_year"] >= years[-n_years]]
        left, right = st.columns(2)
        money = long_frame(shown, {"revenue": "Revenue", "net_income": "Net income"}, 1e9, usd)
        left.altair_chart(
            line_chart(money, "Value", "Revenue and net income", ",.0f", "USD billions"),
            width="stretch",
        )
        margins = long_frame(
            shown,
            {
                "gross_margin_pct": "Gross margin",
                "operating_margin_pct": "Operating margin",
                "net_margin_pct": "Net margin",
            },
            1,
            pct,
        )
        right.altair_chart(
            line_chart(margins, "Value", "Margins", ".0f", "Percent of revenue"),
            width="stretch",
        )
        if latest and latest["gross_margin_pct"] is None:
            right.caption(f"{ticker} reports no cost of revenue, so it has no gross margin.")
        with st.expander("Table view: financials"):
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Fiscal year": row["fiscal_year"],
                            "Period end": row["period_end"],
                            "Revenue": usd(row["revenue"]),
                            "Gross profit": usd(row["gross_profit"]),
                            "Operating income": usd(row["operating_income"]),
                            "Net income": usd(row["net_income"]),
                            "Gross margin": pct(row["gross_margin_pct"]),
                            "Operating margin": pct(row["operating_margin_pct"]),
                            "Net margin": pct(row["net_margin_pct"]),
                            "Revenue growth": pct(row["revenue_growth_yoy_pct"]),
                        }
                        for row in reversed(shown)
                    ]
                ),
                hide_index=True,
                width="stretch",
            )
            st.caption("Source: XBRL company facts (SEC), cleaned and checked by dbt.")

    st.subheader("Risk factors")
    try:
        risk_years = get(f"/companies/{ticker}/risks")["available_fiscal_years"]
    except ApiError as e:
        risk_years = []
        st.info(e.detail)
    except Exception as e:
        risk_years = []
        show_error(e)
    if risk_years:
        year = st.selectbox(
            "10-K", risk_years, format_func=lambda y: f"Fiscal {y}", key=f"risk-year-{ticker}"
        )
        data = get(f"/companies/{ticker}/risks", fiscal_year=year)
        counts = pd.DataFrame(
            [
                {"Category": k.replace("_", " "), "Risk factors": v}
                for k, v in data["by_category"].items()
                if v
            ]
        )
        left, right = st.columns([2, 3])
        bars = (
            alt.Chart(counts, title=f"By category, fiscal {year} ({data['risk_count']} total)")
            .mark_bar(color=MAGNITUDE, cornerRadiusEnd=4)
            .encode(
                x=alt.X("Risk factors:Q", axis=alt.Axis(tickMinStep=1, grid=True)),
                y=alt.Y("Category:N", sort="-x", title=None, axis=alt.Axis(labelOverlap=False)),
                tooltip=["Category:N", "Risk factors:Q"],
            )
        )
        labels = bars.mark_text(align="left", dx=4, color="gray").encode(text="Risk factors:Q")
        left.altair_chart((bars + labels).properties(height=alt.Step(26)), width="stretch")
        with right:
            only_changed = st.toggle("Only new and rewritten", key=f"changed-{ticker}-{year}")
            items = [
                x for x in data["risks"] if not only_changed or x["change"] in ("new", "rewritten")
            ]
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Change": CHANGE_LABELS.get(x["change"], x["change"]),
                            "Category": x["category"].replace("_", " "),
                            "Risk factor": x["title"],
                            "Summary": x["summary"],
                            "Evidence": x["evidence"][0]["sec_url"] if x["evidence"] else None,
                        }
                        for x in items
                    ]
                ),
                hide_index=True,
                width="stretch",
                height=360,
                column_config={
                    "Evidence": st.column_config.LinkColumn(display_text="Item 1A"),
                    "Risk factor": st.column_config.TextColumn(width="large"),
                },
            )
            removed = data["removed_since_prior"]
            if removed:
                with st.expander(f"Removed since the prior 10-K ({len(removed)})"):
                    for x in removed:
                        st.markdown(f"- **{x['category'].replace('_', ' ')}**: {x['title']}")
        st.caption(
            f"Extracted from Item 1A of the [10-K filed {data['filed_at']}]({data['sec_url']}) "
            "by Claude (structured output), audited before publishing."
        )

    try:
        alerts = get("/alerts", ticker=ticker, limit=10)
    except Exception:
        alerts = []
    if alerts:
        st.subheader("Recent alerts")
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Filed": a["filed_at"],
                        "Form": a["form"],
                        "Alert": a["subject"],
                        "Status": a["status"],
                        "Filing": a["sec_url"],
                    }
                    for a in alerts
                ]
            ),
            hide_index=True,
            width="stretch",
            column_config={"Filing": st.column_config.LinkColumn(display_text="SEC")},
        )


# =============================================================================== What changed
with changes_tab:
    try:
        recent = get("/changes", limit=200)
    except Exception as e:
        show_error(e)
        recent = []
    if not recent:
        st.info("No what-changed reports yet: they appear once a company has two 10-Ks loaded.")
    else:
        filt = st.multiselect("Companies", tickers, format_func=company_label, key="chg-filter")
        rows = [x for x in recent if not filt or x["ticker"] in filt]
        latest_only = st.toggle("Latest 10-K per company only", value=True, key="chg-latest")
        if latest_only:
            seen: set[str] = set()
            rows = [x for x in rows if not (x["ticker"] in seen or seen.add(x["ticker"]))]
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Company": x["ticker"],
                        "Fiscal year": f"FY{x['fiscal_year']} vs FY{x['prior_fiscal_year']}",
                        "Filed": x["filed_at"],
                        "New risks": x["new_risk_count"],
                        "Removed": x["removed_risk_count"],
                        "Rewritten": x["rewritten_risk_count"],
                        "Sections changed": x["sections_changed"],
                        "Number moves": x["number_move_count"],
                        "Report": "yes" if x["has_report"] else "no",
                    }
                    for x in rows
                ]
            ),
            hide_index=True,
            width="stretch",
        )
        options = {x["accession_no"]: x for x in rows}
        acc = st.selectbox(
            "Report",
            list(options),
            format_func=lambda a: (
                f"{options[a]['ticker']} · 10-K fiscal {options[a]['fiscal_year']} "
                f"(filed {options[a]['filed_at']})"
            ),
            key="chg-pick",
        )
        if acc:
            d = get(f"/filings/{acc}/changes")
            st.subheader(f"{d['company_name']} ({d['ticker']}): fiscal {d['fiscal_year']} 10-K")
            st.caption(
                f"Compared with [fiscal {d['prior_fiscal_year']}]({d['prior_sec_url']}) · "
                f"[read this 10-K on SEC.gov]({d['sec_url']}) · detector {d['detector_version']}"
            )
            rc, s = d["risk_counts"], d["sections"]
            m = st.columns(6)
            m[0].metric("New risks", rc["new"])
            m[1].metric("Removed risks", rc["removed"])
            m[2].metric("Rewritten risks", rc["rewritten"])
            m[3].metric("Paragraphs added", s["paragraphs_added"])
            m[4].metric("Paragraphs removed", s["paragraphs_removed"])
            m[5].metric("Paragraphs rewritten", s["paragraphs_rewritten"])

            left, right = st.columns([3, 2])
            with left:
                if d["report"]:
                    urls = {k: v.get("sec_url") for k, v in d["report_citations"].items()}
                    with st.container(border=True):
                        st.markdown(linkify(smaller_headings(d["report"]), urls))
                    st.caption(
                        "Written by Claude from the differences the code found; it passed the "
                        "guard (every sentence cites a source, every number matches)."
                    )
                    with st.expander(f"Sources ({len(d['report_citations'])})"):
                        for ref, cit in d["report_citations"].items():
                            name = cit.get("title") or cit.get("section") or cit.get("metric")
                            if cit.get("kind") == "stat":
                                name = f"Item {cit.get('item')}: paragraph counts"
                            st.markdown(f"**[{ref}]({cit.get('sec_url')})** {cut(name, 160)}")
                            if cit.get("text"):
                                st.caption(cut(cit["text"], 500))
                else:
                    st.info(
                        "No report for this filing (not written yet, or it failed the guard). "
                        "The detected changes are listed here."
                    )
            with right:
                for kind in ("new", "removed", "rewritten"):
                    items = d["risk_changes"][kind]
                    title = f"{kind.capitalize()} risk factors ({len(items)})"
                    with st.expander(title, expanded=kind == "new"):
                        for x in items:
                            st.markdown(f"**{x['title']}**")
                            if kind == "rewritten":
                                st.caption(f"Was: {cut(x.get('prior_title'), 240)}")
                            st.caption(f"{x['category'].replace('_', ' ')} · {x['summary']}")
                if d["number_moves"]:
                    st.markdown("**Big moves in key numbers** (from SQL)")
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Metric": nm["label"],
                                    "Before": pct(nm.get("prior_value")),
                                    "After": pct(nm.get("value")),
                                    "Change": pp(nm.get("change_pp")),
                                }
                                for nm in d["number_moves"]
                            ]
                        ),
                        hide_index=True,
                        width="stretch",
                    )
                by_item = d["sections"]["by_item"]
                if by_item:
                    st.markdown("**Paragraphs by section**")
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Item": item,
                                    "Added": v.get("added", 0),
                                    "Removed": v.get("removed", 0),
                                    "Rewritten": v.get("rewritten", 0),
                                    "Same": v.get("same", 0),
                                }
                                for item, v in sorted(by_item.items())
                            ]
                        ),
                        hide_index=True,
                        width="stretch",
                    )

STATE_LABELS = {"COMPLETE": "succeeded", "FAIL": "failed", "ABORT": "stopped", "START": "running",
                "RUNNING": "running"}  # fmt: skip

with lineage_tab:
    st.caption(
        "What each pipeline task reads and writes, from the OpenLineage events Airflow sent in "
        "the last 30 days. Tasks appear once they have run."
    )
    try:
        graph = get("/lineage")
    except Exception as e:
        show_error(e)
        graph = None
    if graph is not None and not graph["jobs"]:
        st.info("No lineage yet: run a DAG in Airflow and its tasks appear here.")
    elif graph is not None:
        labels_by_id = {d["id"]: f"{d['label']} ({d['kind']})" for d in graph["datasets"]}
        ids = sorted(labels_by_id, key=labels_by_id.get)
        pick = st.selectbox(
            "Show what feeds and reads one dataset",
            [None, *ids],
            format_func=lambda i: "All datasets" if i is None else labels_by_id[i],
            key="lineage-dataset",
        )
        try:
            dot = get("/lineage", format="dot", dataset=pick)["dot"]
            st.graphviz_chart(dot, width="stretch")
        except Exception as e:
            show_error(e)
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Task": j["name"],
                        "Latest run": STATE_LABELS.get(j["state"], j["state"].lower()),
                        "Last event": j["last_event_at"],
                        "Last success": j["last_success_at"],
                        "Runs (30 days)": j["runs"],
                        "Reads": len(j["inputs"]),
                        "Writes": len(j["outputs"]),
                    }
                    for j in graph["jobs"]
                    if pick is None or pick in j["inputs"] + j["outputs"]
                ]
            ),
            hide_index=True,
            width="stretch",
        )
