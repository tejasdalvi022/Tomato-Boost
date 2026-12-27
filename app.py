import os, json, urllib.request, urllib.error, duckdb, streamlit as st

st.set_page_config(page_title="Tomato Boost", layout="wide")

@st.cache_resource
def load():
    db = duckdb.connect()
    for t in ["orders", "ad_clicks", "ad_impressions", "campaigns", "restaurants", "sessions", "calendar"]:
        db.execute(f"create table raw_{t} as select * from read_parquet('{t}.parquet')")
        if t != "orders":
            db.execute(f"create view {t} as select * from raw_{t}")
    # one row per order, city names fixed
    db.execute("""create table orders as select order_id, any_value(restaurant_id) restaurant_id,
      max(customer_id) customer_id, any_value(order_ts) order_ts, any_value(status) status,
      any_value(items_value_inr) value_inr, any_value(payment_method) payment_method,
      any_value(app_version) app_version,
      any_value(case city when 'New Delhi' then 'Delhi' when 'Calcutta' then 'Kolkata'
        when 'Bangalore' then 'Bengaluru' when 'Bombay' then 'Mumbai' else city end) city
      from raw_orders group by order_id""")
    # attributed: delivered within 24 hours of the last click
    db.execute("""create table attributed as select o.order_id, o.restaurant_id, o.order_ts, o.value_inr
      from orders o asof join ad_clicks c on o.customer_id=c.customer_id
      and o.restaurant_id=c.restaurant_id and o.order_ts>=c.click_ts
      where o.status='delivered' and o.order_ts-c.click_ts <= interval 24 hour""")
    db.execute("set enable_external_access=false")
    return db

def q(sql):
    return load().cursor().execute(sql).df()

page = st.sidebar.radio("View", ["Ads team", "Restaurant", "Ask the data"])

if page != "Ask the data":
    where = "true"
    if page == "Restaurant":
        r = q("select restaurant_id, name from restaurants where restaurant_id in (select restaurant_id from campaigns) order by name")
        names = dict(zip(r.restaurant_id, r["name"]))
        rid = st.selectbox("Restaurant", list(names), format_func=names.get)
        where = f"restaurant_id='{rid}'"
    st.title("Boost performance")
    spend, clicks = q(f"select sum(cost_inr) s, count(*) n from ad_clicks where {where}").iloc[0]
    orders, gmv = q(f"select count(*) n, coalesce(sum(value_inr),0) g from attributed where {where}").iloc[0]
    a, b, c, d = st.columns(4)
    a.metric("Ad spend", f"₹{spend:,.0f}")
    b.metric("Clicks", f"{clicks:,.0f}")
    c.metric("Orders after a click", f"{orders:,.0f}")
    d.metric("Attributed ROAS", f"{gmv/spend:.2f}x")
    st.info("Attributed ROAS is not proof that ads caused the orders. The city rollout estimate is 0.46x (range -0.44 to 1.33).")
    st.subheader("Weekly ad spend (₹)")
    st.bar_chart(q(f"select date_trunc('week', click_ts) as week_start, sum(cost_inr) as spend from ad_clicks where {where} group by 1 order by 1"), x="week_start", y="spend")

else:
    st.title("Ask the data")
    try:
        key = st.secrets.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY")
    except FileNotFoundError:
        key = os.getenv("GEMINI_API_KEY")
    if not key:
        st.warning("Set GEMINI_API_KEY, then restart the app."); st.stop()
    with st.form("ask"):
        question = st.text_input("Question")
        sent = st.form_submit_button("Ask")
    if sent and question:
        schema = q("select table_name, string_agg(column_name, ', ') as cols from information_schema.columns where table_name not like 'raw%' group by 1").to_string()
        prompt = f"""Write DuckDB SQL for these tables:\n{schema}
GMV = sum(value_inr) where status='delivered'. Ad spend = sum(cost_inr). CTR = clicks/impressions.
ROAS = attributed value_inr / ad spend. Data is April to October 2026.
AOV = avg(value_inr) of delivered orders. CTR = sum of clicks / sum of impressions: aggregate ad_clicks and ad_impressions separately.
Week 1 starts 2026-04-06 (Monday). A restaurant ran Boost if it is in campaigns. These terms need no clarification.
Join restaurants for cuisine; join calendar to other data on city and date.
Reply with one SELECT only, no markdown. If the question is ambiguous reply 'ASK: <question>'.
If it asks to change data or cannot be answered reply 'NO: <reason>'."""
        try:
            model = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
            body = {"system_instruction": {"parts": [{"text": prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": question}]}]}
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "x-goog-api-key": key.strip()})
            try:
                with st.spinner("Asking Gemini, please wait..."), urllib.request.urlopen(req, timeout=60) as r:
                    reply = json.load(r)
            except urllib.error.HTTPError as err:
                raise RuntimeError(f"{err.code}: {err.read().decode()[:400]}")
            parts_out = reply["candidates"][0]["content"]["parts"]
            sql = "".join(p.get("text", "") for p in parts_out if not p.get("thought")).strip().strip("`").removeprefix("sql").strip()
            if sql.startswith(("ASK:", "NO:")):
                st.write(sql.split(":", 1)[1])
            else:
                st.code(sql, language="sql")
                parts = duckdb.extract_statements(sql)
                if len(parts) != 1 or parts[0].type != duckdb.StatementType.SELECT:
                    st.error("Only read-only questions are allowed.")
                else:
                    df = q(sql)
                    st.dataframe(df, hide_index=True)
                    if len(df) > 1 and df.shape[1] == 2:
                        st.bar_chart(df, x=df.columns[0], y=df.columns[1])
        except Exception as e:
            st.error(f"Could not answer: {e}")
