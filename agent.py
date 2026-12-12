"""GA6 'The chart without a CSV' night agent.

Polls the GA6 night-chart status every 30 s. When a chart opens it:
  1. opens the chart page in headless Chromium,
  2. extracts the data (built-in extractors for common chart libraries, then an
     AI Pipe vision model that can run JavaScript in the page to dig further),
  3. commits report.json + README.md + extract.txt to this repo,
  4. submits the commit permalink and reads the grade,
  5. retries during the open window until the score is 1.

Secrets (env): EXAM_EMAIL, EXAM_QUIZSIGN, AIPIPE_TOKEN.  Never printed or published.
"""
import base64, datetime as dt, json, os, re, subprocess, sys, time, traceback
import requests

BASE = os.environ.get("EXAM_BASE", "https://exam.sanand.workers.dev")
QID = "q-night-chart-server"
EMAIL = os.environ["EXAM_EMAIL"].strip()
SIGN = os.environ["EXAM_QUIZSIGN"].strip()
AIPIPE = os.environ.get("AIPIPE_TOKEN", "").strip()
MODEL = os.environ.get("AI_MODEL", "gpt-4.1")
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", str(5 * 3600 + 40 * 60)))
POLL = int(os.environ.get("POLL_SECONDS", "30"))
REPO = os.environ.get("GITHUB_REPOSITORY", "")
DRY = os.environ.get("DRY_RUN") == "1"
OUT = os.environ.get("OUT_DIR", "out")
os.makedirs(OUT, exist_ok=True)
for s in (EMAIL, SIGN, AIPIPE):
    if s and os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{s}")

def log(*a):
    msg = " ".join(str(x) for x in a)
    for s in (EMAIL, SIGN, AIPIPE):
        if s:
            msg = msg.replace(s, "***")
    line = f"[{dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%S')}Z] {msg}"
    print(line, flush=True)
    with open(os.path.join(OUT, "agent.log"), "a") as f:
        f.write(line + "\n")

def params():
    return {"email": EMAIL, "quizSign": SIGN, "questionId": QID}

def status():
    r = requests.get(f"{BASE}/night-chart-status", params=params(), timeout=30, headers={"Cache-Control": "no-store"})
    if r.status_code in (401, 403):
        raise SystemExit(f"Sign-in rejected (HTTP {r.status_code}). Update the EXAM_QUIZSIGN secret.")
    r.raise_for_status()
    return r.json()

def submit(url):
    r = requests.post(f"{BASE}/night-chart-submit", json={"email": EMAIL, "quizSign": SIGN, "url": url}, timeout=60)
    try:
        j = r.json()
    except Exception:
        j = {"error": r.text[:300]}
    return r.status_code, j

# ---------------------------------------------------------------- extraction
EXTRACT_JS = r"""
() => {
  const out = {libs: [], series: [], text: document.body ? document.body.innerText.slice(0, 6000) : ''};
  const push = (lib, label, labels, values, extra) => out.series.push({lib, label, labels, values, extra});
  try { if (window.Chart) { out.libs.push('chartjs');
      const inst = window.Chart.instances ? Object.values(window.Chart.instances) : [];
      for (const c of inst) { const d = c.data || (c.config && c.config.data) || {};
        (d.datasets || []).forEach(ds => push('chartjs', ds.label, d.labels, ds.data)); } } } catch (e) { out.err_chartjs = String(e); }
  try { document.querySelectorAll('.js-plotly-plot').forEach(gd => { out.libs.push('plotly');
      (gd.data || []).forEach(t => push('plotly', t.name, t.x || t.labels, t.y || t.values, {text: t.text, customdata: t.customdata, hovertext: t.hovertext})); }); } catch (e) { out.err_plotly = String(e); }
  try { if (window.echarts) { document.querySelectorAll('div').forEach(el => { const ins = window.echarts.getInstanceByDom(el);
        if (ins) { out.libs.push('echarts'); const o = ins.getOption();
          const xs = (o.xAxis || [])[0] && o.xAxis[0].data; (o.series || []).forEach(s => push('echarts', s.name, xs, s.data)); } }); } } catch (e) { out.err_echarts = String(e); }
  try { if (window.Highcharts && window.Highcharts.charts) { out.libs.push('highcharts');
      window.Highcharts.charts.filter(Boolean).forEach(c => c.series.forEach(s => push('highcharts', s.name, s.points.map(p => p.category ?? p.name ?? p.x), s.points.map(p => p.y)))); } } catch (e) { out.err_hc = String(e); }
  try { const bound = []; document.querySelectorAll('svg *').forEach(el => { if (el.__data__ !== undefined && bound.length < 400) { try { bound.push(JSON.parse(JSON.stringify(el.__data__))); } catch (e) {} } });
      if (bound.length) { out.libs.push('d3'); out.d3_bound = bound.slice(0, 400); } } catch (e) { out.err_d3 = String(e); }
  try { const g = {}; for (const k of Object.keys(window)) { if (/^(webkit|on|chrome)/.test(k)) continue; let v; try { v = window[k]; } catch (e) { continue; }
        if (v && typeof v === 'object' && !(v instanceof Node) && k.length < 40) { try { const s = JSON.stringify(v); if (s && s.length < 60000 && /\d/.test(s) && s.length > 20) g[k] = s.slice(0, 8000); } catch (e) {} } }
      out.globals = g; } catch (e) {}
  out.svgText = [...document.querySelectorAll('svg text')].map(t => t.textContent).slice(0, 300);
  out.scripts = [...document.scripts].map(s => s.src || ('inline:' + s.textContent.slice(0, 20000)));
  return out;
}
"""

def ask_llm(messages):
    r = requests.post(os.environ.get("AI_BASE", "https://aipipe.org/openai/v1") + "/chat/completions",
                      headers={"Authorization": f"Bearer {AIPIPE}"},
                      json={"model": MODEL, "messages": messages, "temperature": 0,
                            "response_format": {"type": "json_object"}}, timeout=180)
    if r.status_code != 200:
        raise RuntimeError(f"AI Pipe HTTP {r.status_code}: {r.text[:300]}")
    return json.loads(r.json()["choices"][0]["message"]["content"])

SYSTEM = """You extract exact data from an interactive revenue chart in a headless browser.
Goal: the chart's assignment ID (shown on the chart) and the exact revenue for EVERY date code (keys like D01, D02...),
as whole-dollar integers. Exactness matters: read values from the page's data, tooltips or code, never estimate from pixel heights
unless nothing else exists. Values may be hidden in JS (obfuscated arrays, closures, encoded strings, data attributes, fetched JSON);
tooltips may appear only on hover (you can dispatch mousemove/pointer events at element coordinates and read the tooltip DOM).
Watch for traps: decoy series, values in thousands (k) or cents, scaled axes, per-point offsets, hidden or filtered points.
Reply with JSON only, one of:
 {"action":"run_js","code":"() => { ...; return <JSON-serialisable>; }","why":"..."}   (runs in the chart page; result comes back)
 {"action":"screenshot","why":"..."}                                                      (returns a fresh screenshot)
 {"action":"final","assignment":"<ID>","values":{"D01":12345,...},"method":"<how the values were obtained, reproducible>"}
Never include e-mail addresses, tokens or sign-in links in anything you return."""

def solve(attempt_note=""):
    from playwright.sync_api import sync_playwright
    chart_url = f"{BASE}/questionData?" + requests.compat.urlencode(params())
    steps = []
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page(viewport={"width": 1400, "height": 1000})
        pg.goto(chart_url, wait_until="networkidle", timeout=90000)
        time.sleep(4)
        if "launch_url" in (pg.content()[:3000]):
            try:
                j = json.loads(pg.inner_text("body"))
                pg.goto(j["launch_url"], wait_until="networkidle", timeout=90000); time.sleep(4)
            except Exception:
                pass
        shot = pg.screenshot(full_page=True)
        data = pg.evaluate(EXTRACT_JS)
        open(os.path.join(OUT, "extract-raw.json"), "w").write(scrub(json.dumps(data, indent=1)))
        log("libs found:", data.get("libs"), "series:", len(data.get("series", [])))
        html = pg.content()
        if not AIPIPE:
            raise RuntimeError("No AIPIPE_TOKEN set")
        msgs = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": [
                    {"type": "text", "text": attempt_note + "\nAutomatic extraction (chart libraries, d3 data, globals, svg text, scripts):\n"
                     + json.dumps(data)[:90000] + "\n\nPage HTML (truncated):\n" + html[:40000]},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(shot).decode()}}]}]
        for turn in range(12):
            reply = ask_llm(msgs)
            act = reply.get("action")
            log(f"LLM turn {turn}: {act} {str(reply.get('why', ''))[:160]}")
            msgs.append({"role": "assistant", "content": json.dumps(reply)})
            if act == "final":
                steps.append(reply)
                br.close()
                return reply, steps
            if act == "run_js":
                code = reply.get("code", "")
                steps.append({"run_js": code})
                try:
                    res = pg.evaluate(code)
                    txt = json.dumps(res)[:60000]
                except Exception as e:
                    txt = "ERROR: " + str(e)[:2000]
                msgs.append({"role": "user", "content": "Result:\n" + txt})
            elif act == "screenshot":
                s2 = pg.screenshot(full_page=True)
                msgs.append({"role": "user", "content": [{"type": "text", "text": "Screenshot:"},
                             {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(s2).decode()}}]})
            else:
                msgs.append({"role": "user", "content": "Invalid action. Reply with run_js, screenshot or final."})
        br.close()
    raise RuntimeError("LLM did not finish within 12 turns")

def clean_values(vals):
    out = {}
    for k, v in (vals or {}).items():
        if isinstance(v, str):
            v = re.sub(r"[^\d.\-]", "", v)
        out[str(k).strip()] = int(round(float(v)))
    return dict(sorted(out.items()))

def scrub(text):
    for s in (EMAIL, SIGN, AIPIPE):
        if s:
            text = text.replace(s, "[redacted]")
    text = re.sub(r"quizSign=[^&\s\"']+", "quizSign=[redacted]", text)
    text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[email]", text)
    return text

def publish(final, steps, n):
    report = {"assignment": str(final["assignment"]).strip(), "values": clean_values(final["values"])}
    folder = "."
    json.dump(report, open(os.path.join(folder, "report.json"), "w"), indent=2)
    open("README.md", "w").write(scrub(
        "# GA6 night chart report\n\n"
        f"Assignment `{report['assignment']}`, {len(report['values'])} date codes, attempt {n}, "
        f"generated {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC by an unattended agent (GitHub Actions + headless Chromium + AI Pipe).\n\n"
        "`report.json` holds the extracted revenue per date code in whole dollars; `extract.txt` holds the reproducible extraction steps.\n"))
    extract = ["Reproducible extraction steps for the GA6 night chart.",
               "1. Open the chart page in headless Chromium (Playwright) and wait for network idle.",
               "2. Run the generic extractor below (Chart.js / Plotly / ECharts / Highcharts / d3-bound data / globals / svg text).",
               "3. A vision LLM (AI Pipe, " + MODEL + ") inspected the result and ran the JavaScript probes listed below in the page.",
               "4. Values were rounded to whole dollars and written to report.json.", "",
               "Method reported by the agent: " + str(final.get("method", "")), "",
               "--- generic extractor ---", EXTRACT_JS, "", "--- JavaScript probes run in the page, in order ---"]
    for s in steps:
        if "run_js" in s:
            extract += [s["run_js"], ""]
    open("extract.txt", "w").write(scrub("\n".join(extract)))
    if DRY:
        return "https://github.com/DRY/RUN/blob/0000000/report.json", report
    subprocess.run(["git", "add", "report.json", "README.md", "extract.txt"], check=True)
    subprocess.run(["git", "-c", "user.name=night-chart-agent", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                    "commit", "-m", f"Night chart report {report['assignment']} attempt {n}"], check=True)
    subprocess.run(["git", "push"], check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"]).decode().strip()
    return f"https://github.com/{REPO}/blob/{sha}/report.json", report

def disable_self():
    if os.environ.get("GITHUB_ACTIONS") and os.environ.get("GH_TOKEN"):
        subprocess.run(["gh", "workflow", "disable", "night-chart.yml", "-R", REPO], check=False)

def main():
    t0 = time.time(); attempts = 0; last_note = ""
    log("agent started; polling every", POLL, "s")
    while time.time() - t0 < RUN_SECONDS:
        try:
            st = status()
        except SystemExit:
            raise
        except Exception as e:
            log("status error:", e); time.sleep(POLL); continue
        score = float(st.get("score") or 0)
        if score >= 1:
            log("best score is already 1 - nothing left to do; disabling the workflow")
            disable_self(); return
        if not st.get("active"):
            time.sleep(POLL); continue
        attempts += 1
        log(f"CHART OPEN (deadline {st.get('deadline')}); attempt {attempts}; best score {score}")
        try:
            final, steps = solve(last_note)
            url, report = publish(final, steps, attempts)
            log("published", url, "with", len(report["values"]), "values")
            code, res = submit(url)
            log("submit HTTP", code, "->", json.dumps(res)[:300])
            if code == 200 and float(res.get("score") or 0) >= 1:
                log("full score - done"); disable_self(); return
            last_note = (f"Previous attempt scored {res.get('correct')}/{res.get('total')} exact values "
                         f"(submitted {len(report['values'])} values, method: {final.get('method')}). "
                         "Some values or keys were wrong or missing - find a more exact source of the data.")
        except Exception as e:
            log("attempt failed:", e); log(traceback.format_exc()[-1500:])
            last_note = f"Previous attempt crashed: {str(e)[:300]}"
        if attempts >= 8:
            log("8 attempts in this run; waiting for the next window"); attempts = 0; time.sleep(600)
        else:
            time.sleep(20)
    log("run time budget used; the next scheduled run continues the watch")

if __name__ == "__main__":
    main()
