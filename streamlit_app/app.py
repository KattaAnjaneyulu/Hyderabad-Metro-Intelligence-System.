"""
Hyderabad Metro Intelligence System - Streamlit edition.

This app re-uses the backend logic from hydmetro_pro.py (the Flask version
that runs on Render). The Flask file is NOT modified; we call its API routes
in-process through Flask's test client, so both deployments share one brain.
"""
import os
import sys
import time
from datetime import datetime

import streamlit as st

st.set_page_config(
    page_title="Hyderabad Metro Intelligence",
    page_icon="🚇",
    layout="wide",
)

# --- Secrets -> environment (must happen BEFORE importing the backend) ------
try:
    for _k in ("GEMINI_API_KEY", "GEMINI_MODEL"):
        if _k in st.secrets:
            os.environ.setdefault(_k, str(st.secrets[_k]))
except Exception:
    pass  # no secrets configured - AI advisory is simply switched off

# --- Make the repo root importable (this file lives in /streamlit_app) ------
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import folium  # noqa: E402
from streamlit_folium import st_folium  # noqa: E402

import hydmetro_pro as core  # noqa: E402

LINE_COLORS = {"Red": "#ef4444", "Blue": "#3b82f6", "Green": "#22c55e"}
STATIONS = {s["id"]: s for s in core.STATIONS_LIST}
LABEL_TO_ID = {f"{s['name']} · {s['line']} ({s['id']})": s["id"] for s in core.STATIONS_LIST}
LABELS = list(LABEL_TO_ID.keys())


# ---------------------------------------------------------------------------
# Backend plumbing
# ---------------------------------------------------------------------------
@st.cache_resource
def get_client():
    """One Flask test client for the whole server process."""
    # Cache live-weather lookups (the Flask code calls the weather API once per
    # station in a route, which is slow on a shared server).
    if not getattr(core, "_wx_patched", False):
        original = core.get_live_weather
        store = {}

        def cached_weather(lat=None, lng=None):
            key = (round(lat if lat is not None else 17.385, 2),
                   round(lng if lng is not None else 78.4867, 2))
            hit = store.get(key)
            if hit and time.time() - hit[0] < 900:
                return hit[1]
            value = original(lat, lng)
            store[key] = (time.time(), value)
            return value

        core.get_live_weather = cached_weather
        core._wx_patched = True
    return core.app.test_client()


def api_post(path, payload):
    resp = get_client().post(path, json=payload)
    return resp.get_json()


@st.cache_data(ttl=15, show_spinner=False)
def live_trains():
    resp = get_client().get("/api/live-map")
    return (resp.get_json() or {}).get("trains", [])


@st.cache_data(ttl=60, show_spinner=False)
def nearest_info(station_id):
    return api_post("/api/nearest", {"station_id": station_id})


def ai_advisory(primary):
    """Server-side Gemini call (the API key never reaches the browser)."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        return None
    try:
        from google import genai

        client = genai.Client(api_key=key)
        seq = primary["sequence"]
        prompt = (
            f"Analyze this metro route: {seq[0]['name']} -> {seq[-1]['name']}. "
            f"Stops: {len(seq)}, Distance: {primary['total_km']} km, "
            f"Peak load: {primary['load']}%, Interchanges: {primary['interchanges']}. "
            "Give ONE helpful transit advisory (max 25 words). "
            "Mention a specific station if relevant."
        )
        model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        out = client.models.generate_content(model=model, contents=prompt)
        return (out.text or "").strip() or None
    except Exception as exc:  # network / quota / model name problems
        return f"(AI advisory unavailable: {type(exc).__name__})"


def load_badge(pct):
    if pct >= 70:
        return "🔴 Crowded"
    if pct >= 40:
        return "🟡 Moderate"
    return "🟢 Comfortable"


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------
st.session_state.setdefault("plan", None)
st.session_state.setdefault("saved_routes", [])
st.session_state.setdefault("advisory", None)

# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
now = core.get_ist_now()
h1, h2 = st.columns([4, 1])
with h1:
    st.title("🚇 Hyderabad Metro Intelligence System")
    st.caption("Live network map · AI route planner · Crowd prediction")
with h2:
    st.metric("IST time", now.strftime("%I:%M %p"))

tab_home, tab_map, tab_plan, tab_stn, tab_tix = st.tabs(
    ["🏠 Home", "🗺️ Map", "🧭 Planner", "ℹ️ Stations", "🎫 Tickets"]
)

# ---------------------------------------------------------------------------
# HOME
# ---------------------------------------------------------------------------
with tab_home:
    trains = live_trains()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Stations", len(core.STATIONS_LIST))
    c2.metric("Lines", len(core.CONNECTIONS))
    c3.metric("Trains running now", len(trains))
    c4.metric("Network span", "72.4 km")

    st.subheader("Your nearest station")
    default_idx = next((i for i, l in enumerate(LABELS) if l.startswith("Ameerpet · Red")), 0)
    pick = st.selectbox("Choose the station you are at", LABELS, index=default_idx, key="home_station")
    info = nearest_info(LABEL_TO_ID[pick])

    if info:
        st.write(f"**{info.get('greeting', 'Hello')}!** Here is the live picture for "
                 f"**{info['station']['name']}**.")
        w = info.get("weather", {})
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Weather", f"{w.get('temp', '--')}°C")
        m1.caption(w.get("condition", ""))
        m2.metric("Humidity", f"{w.get('humidity', '--')}%")
        # NB: the Flask route names these the other way round:
        # 'load_val' is the text label, 'load_label' is the 0-100 score.
        crowd_pct = float(info.get("load_label", 0) or 0)
        m3.metric("Predicted crowd", f"{info.get('load_val', '--')} ({crowd_pct:.0f}%)")
        m3.caption(load_badge(crowd_pct))
        m4.metric("Active trips", info.get("active_trips", "--"))

        st.markdown("**Next trains**")
        upcoming = info.get("upcoming", [])
        if upcoming:
            rows = [{
                "Line": u["line"],
                "Towards": u["final_stop"],
                "Platform": u["platform"],
                "Arrives": u["arrival_time"],
                "ETA (mm:ss)": u["eta"],
            } for u in upcoming]
            st.dataframe(rows, width="stretch", hide_index=True)
        else:
            st.info("No trains in the next two hours (service runs roughly 4 AM – 11 PM).")

# ---------------------------------------------------------------------------
# MAP
# ---------------------------------------------------------------------------
with tab_map:
    top_a, top_b = st.columns([4, 1])
    top_a.subheader("Live network map")
    if top_b.button("🔄 Refresh trains"):
        live_trains.clear()
        st.rerun()

    fmap = folium.Map(location=[17.42, 78.45], zoom_start=11, tiles="OpenStreetMap")

    for line, ids in core.CONNECTIONS.items():
        coords = [(STATIONS[i]["lat"], STATIONS[i]["lng"]) for i in ids if i in STATIONS]
        folium.PolyLine(coords, color=LINE_COLORS[line], weight=5, opacity=0.8,
                        tooltip=f"{line} Line").add_to(fmap)

    for s in core.STATIONS_LIST:
        folium.CircleMarker(
            (s["lat"], s["lng"]), radius=5, color=LINE_COLORS[s["line"]],
            fill=True, fill_color="white", fill_opacity=1, weight=2,
            tooltip=f"{s['name']} ({s['line']})",
        ).add_to(fmap)

    for t in live_trains():
        a, b = STATIONS.get(t["from_id"]), STATIONS.get(t["to_id"])
        if not a or not b:
            continue
        p = t["progress"]
        lat = a["lat"] + (b["lat"] - a["lat"]) * p
        lng = a["lng"] + (b["lng"] - a["lng"]) * p
        folium.Marker(
            (lat, lng),
            icon=folium.Icon(color={"Red": "red", "Blue": "blue", "Green": "green"}[t["line"]],
                             icon="train", prefix="fa"),
            tooltip=f"{t['line']} line → {t['final_stop']} · {t['speed']} km/h",
        ).add_to(fmap)

    st_folium(fmap, height=560, use_container_width=True, returned_objects=[], key="metro_map")
    st.caption(f"{len(live_trains())} trains on the network right now · map © OpenStreetMap contributors")

# ---------------------------------------------------------------------------
# PLANNER
# ---------------------------------------------------------------------------
with tab_plan:
    st.subheader("Trip planner")
    pa, pb = st.columns(2)
    start_label = pa.selectbox("From", LABELS, index=0, key="plan_from")
    end_idx = next((i for i, l in enumerate(LABELS) if l.startswith("HITEC City")), len(LABELS) - 1)
    end_label = pb.selectbox("To", LABELS, index=end_idx, key="plan_to")

    pc, pd_ = st.columns([1, 2])
    use_time = pc.checkbox("Leave at a specific time")
    planned = pc.time_input("Departure time", value=now.time().replace(second=0, microsecond=0),
                            disabled=not use_time)
    with pd_:
        st.write("**Route optimisation**")
        o1, o2, o3 = st.columns(3)
        pref_comfort = o1.checkbox("Low crowds")
        pref_speed = o2.checkbox("Fast path")
        pref_scenic = o3.checkbox("Scenic views")

    if st.button("Plan my route", type="primary"):
        payload = {
            "from": LABEL_TO_ID[start_label],
            "to": LABEL_TO_ID[end_label],
            "prefs": {"comfort": pref_comfort, "speed": pref_speed, "scenic": pref_scenic},
        }
        if use_time:
            payload["planned_time"] = planned.strftime("%H:%M")
        with st.spinner("Calculating routes and crowd levels..."):
            st.session_state.plan = api_post("/api/plan", payload)
            st.session_state.advisory = None

    plan = st.session_state.plan
    if plan is None:
        st.info("Pick a start and end station, then press **Plan my route**.")
    elif plan.get("status") != "success":
        st.warning(plan.get("message", "No route found."))
    else:
        prim = plan["primary"]
        seq = prim["sequence"]
        st.success(f"{seq[0]['name']}  →  {seq[-1]['name']}")

        k1, k2, k3, k4, k5 = st.columns(5)
        k1.metric("Time", f"{prim['duration']} min")
        k2.metric("Distance", f"{prim['total_km']} km")
        k3.metric("Fare", f"₹{prim['fare']}")
        k4.metric("Peak crowd", f"{prim['load']:.0f}%")
        k4.caption(load_badge(prim["load"]))
        k5.metric("Interchanges", prim["interchanges"])

        if st.button("🤖 Get AI advisory"):
            with st.spinner("Asking Gemini..."):
                st.session_state.advisory = ai_advisory(prim) or "Add GEMINI_API_KEY in the app secrets to enable this."
        if st.session_state.advisory:
            st.info(st.session_state.advisory)

        for adv in prim.get("personalized_advices", []):
            st.warning(f"**{adv['title']}** — {adv['text']}")

        for g in prim.get("guides", []):
            with st.expander(f"Interchange at {g['station']} · about {g['time_estimate']}"):
                for step in g.get("steps", []):
                    st.write(f"• {step}")

        st.markdown("**Stops**")
        def _km_from_prev(i):
            if i == 0:
                return 0.0
            a, b = seq[i - 1], seq[i]
            return round(core.haversine(a["lat"], a["lng"], b["lat"], b["lng"]), 2)

        def _pct(v):
            try:
                return f"{float(v):.0f}%"
            except (TypeError, ValueError):
                return "--"

        st.dataframe(
            [{"#": i + 1, "Station": s["name"], "Line": s["line"],
              "Reaching at": s.get("reaching_at", "--"),
              "Km from previous": _km_from_prev(i),
              "Predicted crowd": _pct(s.get("predicted_load"))}
             for i, s in enumerate(seq)],
            width="stretch", hide_index=True,
        )

        e = prim.get("eco", {})
        st.caption(f"🌱 Compared with driving: saves about {e.get('co2', 0)} kg CO₂ · "
                   f"≈ {e.get('calories', 0)} kcal if you walk to the station")

        if plan.get("alternatives"):
            with st.expander(f"{len(plan['alternatives'])} alternative route(s)"):
                for n, alt in enumerate(plan["alternatives"], 1):
                    st.write(f"**Option {n}:** {alt['duration']} min · {alt['total_km']} km · "
                             f"₹{alt['fare']} · crowd {alt['load']}% · "
                             f"{alt['interchanges']} interchange(s)")

        if st.button("💾 Save this route to Tickets"):
            st.session_state.saved_routes.append({
                "from": seq[0]["name"], "to": seq[-1]["name"],
                "duration": prim["duration"], "fare": prim["fare"],
                "km": prim["total_km"], "saved": datetime.now().strftime("%d %b %Y, %I:%M %p"),
            })
            st.toast("Route saved ✅")

# ---------------------------------------------------------------------------
# STATIONS
# ---------------------------------------------------------------------------
with tab_stn:
    st.subheader("Station directory")
    f1, f2 = st.columns([2, 1])
    q = f1.text_input("Search stations", placeholder="e.g. Ameerpet")
    line_filter = f2.multiselect("Line", list(LINE_COLORS), default=list(LINE_COLORS))

    shown = [s for s in core.STATIONS_LIST
             if s["line"] in line_filter and q.lower() in s["name"].lower()]
    st.dataframe(
        [{"Station": s["name"], "Line": s["line"], "ID": s["id"],
          "Latitude": round(s["lat"], 4), "Longitude": round(s["lng"], 4)} for s in shown],
        width="stretch", hide_index=True,
    )

    if shown:
        chosen = st.selectbox(
            "Station details", [f"{s['name']} · {s['line']} ({s['id']})" for s in shown])
        sd = STATIONS[chosen.rsplit("(", 1)[1].rstrip(")")]
        st.markdown(f"### {sd['name']}  ·  {sd['line']} Line")
        if sd.get("description"):
            st.write(sd["description"])
        if sd.get("amenities"):
            st.write("**Amenities:** " + " · ".join(sd["amenities"]))

    st.markdown("### Interchange hubs")
    for name, d in core.INTERCHANGE_DATA.items():
        with st.expander(f"{name} — {' ⇄ '.join(d['lines'])} · {d['time_estimate']}"):
            for p in d["platforms"]:
                st.write(f"**{p['pair']}:** {p['text']}")
            for step in d["guidance"]:
                st.write(f"• {step}")

# ---------------------------------------------------------------------------
# TICKETS
# ---------------------------------------------------------------------------
with tab_tix:
    st.subheader("Saved routes")
    saved = st.session_state.saved_routes
    if not saved:
        st.info("Nothing saved yet. Plan a route and press **Save this route to Tickets**.")
    else:
        for i, r in enumerate(reversed(saved), 1):
            st.write(f"**{i}. {r['from']} → {r['to']}** — {r['duration']} min · "
                     f"{r['km']} km · ₹{r['fare']}  \n_saved {r['saved']}_")
        if st.button("Clear saved routes"):
            st.session_state.saved_routes = []
            st.rerun()
        st.caption("Saved routes last for this browser session only.")

    st.subheader("Send feedback")
    with st.form("feedback_form", clear_on_submit=True):
        cat = st.selectbox("Category", ["System Experience", "Network Accuracy",
                                         "Neural Timing", "Feature Matrix"])
        mood = st.select_slider("How was it?", ["negative", "neutral", "positive"], value="neutral")
        msg = st.text_area("Your message", height=100)
        if st.form_submit_button("Send"):
            if msg.strip():
                api_post("/api/feedback", {
                    "id": int(time.time() * 1000), "message": msg.strip(),
                    "category": cat, "sentiment": mood,
                    "date": datetime.now().strftime("%d %b %Y, %H:%M"),
                })
                st.success("Thank you — feedback received.")
            else:
                st.warning("Please write a message first.")

st.divider()
st.caption("Hyderabad Metro Intelligence System · Streamlit edition · "
           "schedules are simulated from generated GTFS data")
