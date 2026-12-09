#!/usr/bin/env python3
"""DailyEconews - codzienny przegląd wiadomości ekonomicznych (PL/EN). Tylko biblioteka standardowa."""
import json, os, re, subprocess, sys, urllib.request, urllib.error, urllib.parse, html
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import xml.etree.ElementTree as ET

HOME = Path(os.environ.get("OUT_DIR") or (Path.home() / "DailyEconews"))
CI = bool(os.environ.get("GITHUB_ACTIONS"))
MODEL = "claude-sonnet-5-5"
MAX_PER_FEED = 12
MAX_STORIES = 28

# Edytuj tę listę, aby dodać/usunąć źródła. Format: (nazwa, adres RSS)
SOURCES = [
    ("European Central Bank", "https://www.ecb.europa.eu/rss/press.html"),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml"),
    ("The Guardian Economics", "https://www.theguardian.com/business/economics/rss"),
    ("CNBC Economy", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
    ("NYT Business", "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml"),
    ("NYT Economy", "https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml"),
    ("Yahoo Finance", "https://finance.yahoo.com/news/rssindex"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
]


def jget(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 DailyEconews/1.0"})
    return json.load(urllib.request.urlopen(req, timeout=20))

# (grupa, nazwa, symbol Yahoo, jednostka)
YAHOO = [
    ("indices", "S&P 500", "^GSPC", ""), ("indices", "Nasdaq Composite", "^IXIC", ""),
    ("indices", "Dow Jones", "^DJI", ""), ("indices", "DAX", "^GDAXI", ""), ("indices", "FTSE 100", "^FTSE", ""),
    ("stocks", "Nvidia", "NVDA", "USD"), ("stocks", "Apple", "AAPL", "USD"), ("stocks", "Microsoft", "MSFT", "USD"),
    ("stocks", "Amazon", "AMZN", "USD"), ("stocks", "Tesla", "TSLA", "USD"),
    ("fx", "EUR/USD", "EURUSD=X", ""),
    ("commodities", "Złoto / Gold", "GC=F", "USD"), ("commodities", "Ropa Brent / Brent", "BZ=F", "USD"),
    ("commodities", "Bitcoin", "BTC-USD", "USD"),
]
NBP = [("EUR", "EUR/PLN"), ("USD", "USD/PLN"), ("GBP", "GBP/PLN"), ("CHF", "CHF/PLN")]

def fetch_markets():
    out, failed = [], []
    for code, name in NBP:
        try:
            r = jget(f"https://api.nbp.pl/api/exchangerates/rates/a/{code.lower()}/last/30/?format=json")["rates"]
            ser = [x["mid"] for x in r]
            out.append({"group": "fx", "name": name, "symbol": "NBP", "unit": "PLN", "price": ser[-1],
                        "change": (ser[-1] / ser[-2] - 1) * 100, "series": ser})
        except Exception as e:
            failed.append(f"{name}: {e}")
    for group, name, sym, unit in YAHOO:
        try:
            q = urllib.parse.quote(sym)
            res = jget(f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?range=1mo&interval=1d")["chart"]["result"][0]
            ser = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
            price = res["meta"].get("regularMarketPrice") or ser[-1]
            ser[-1] = price
            out.append({"group": group, "name": name, "symbol": sym.replace("=X", "").replace("=F", ""), "unit": unit,
                        "price": price, "change": (price / ser[-2] - 1) * 100, "series": ser})
        except Exception as e:
            failed.append(f"{name}: {e}")
    if failed:
        print("Nie pobrano kursów:\n  " + "\n  ".join(failed))
    return out

def api_key():
    k = os.environ.get("ANTHROPIC_API_KEY")
    f = HOME / ".env"
    if not k and f.exists():
        m = re.search(r"ANTHROPIC_API_KEY=(\S+)", f.read_text())
        k = m.group(1) if m else None
    if not k:
        sys.exit("Brak klucza API. Zapisz go w ~/DailyEconews/.env (instrukcja w README).")
    return k

def clean(t):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()

def fetch_feed(name, url, since):
    req = urllib.request.Request(url, headers={"User-Agent": "DailyEconews/1.0"})
    root = ET.fromstring(urllib.request.urlopen(req, timeout=20).read())
    out = []
    for it in root.iter():
        tag = it.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        g = lambda n: next((c for c in it if c.tag.split("}")[-1] == n), None)
        title = clean(g("title").text if g("title") is not None else "")
        link_el = g("link")
        link = (link_el.get("href") or link_el.text or "").strip() if link_el is not None else ""
        desc_el = next((e for e in (g("description"), g("summary")) if e is not None), None)
        desc = clean(desc_el.text if desc_el is not None else "")[:500]
        d_el = next((e for e in (g("pubDate"), g("published"), g("updated"), g("date")) if e is not None), None)
        if d_el is None:
            continue
        try:
            d = parsedate_to_datetime(d_el.text)
        except Exception:
            try:
                d = datetime.fromisoformat(d_el.text.replace("Z", "+00:00"))
            except Exception:
                continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        if d >= since and title and link:
            out.append({"source": name, "title": title, "url": link, "desc": desc, "date": d.isoformat()})
    return sorted(out, key=lambda x: x["date"], reverse=True)[:MAX_PER_FEED]

def ask_claude(items, key):
    listing = "\n".join(f"[{i}] ({a['source']}) {a['title']} :: {a['desc']}" for i, a in enumerate(items))
    prompt = f"""Poniżej lista artykułów z zaufanych źródeł. Wybierz do {MAX_STORIES} najważniejszych informacji ekonomicznych na świecie (bez duplikatów, bez clickbaitu, bez plotek).
ZASADY: opieraj się WYŁĄCZNIE na podanym tekście; nie dodawaj faktów, liczb ani wniosków, których tam nie ma; nie przewiduj przyszłości.
Zwróć WYŁĄCZNIE JSON: lista obiektów {{"id": numer, "category": "markets|central_banks|currencies|commodities|macro|business", "title_pl": "...", "title_en": "...", "summary_pl": "1-2 zdania", "summary_en": "1-2 sentences"}}. Najważniejsza pozycja pierwsza.

{listing}"""
    body = json.dumps({"model": MODEL, "max_tokens": 14000, "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", body, {
        "content-type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"})
    try:
        data = json.load(urllib.request.urlopen(req, timeout=240))
    except urllib.error.HTTPError as e:
        sys.exit(f"Błąd API {e.code}: {e.read().decode('utf-8', 'replace')}")
    text = "".join(b.get("text", "") for b in data["content"])
    return json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip())

PAGE = r"""<!doctype html><html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>DailyEconews</title>
<style>
:root{--bg:#0d0e10;--panel:#141518;--ink:#f2f2ef;--mute:#8b8f98;--line:#2a2c31;--up:#3ddc97;--down:#ff5c5c;--sans:"Helvetica Neue",Helvetica,Arial,sans-serif}
*{box-sizing:border-box}html{color-scheme:dark}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 var(--sans)}
.wrap{max-width:1100px;margin:0 auto;padding:32px 24px 80px}
header{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;border-bottom:3px solid var(--ink);padding-bottom:18px}
h1{font:800 clamp(40px,8vw,84px)/.9 var(--sans);letter-spacing:-.05em;margin:0}
.date{color:var(--mute);margin-top:12px;font-size:14px}
.lang{display:flex;border:1px solid var(--line)}
.lang button{border:0;background:none;color:var(--mute);padding:8px 16px;font:600 14px var(--sans);cursor:pointer}
.lang button[aria-pressed=true]{background:var(--ink);color:var(--bg)}
button:focus-visible,a:focus-visible{outline:2px solid var(--ink);outline-offset:3px}
h3{font:700 13px var(--sans);color:var(--mute);margin:40px 0 0;padding-bottom:8px;border-bottom:1px solid var(--line);letter-spacing:.02em}
.row{display:grid;grid-template-columns:1.6fr 1fr 1fr 1.2fr;align-items:center;gap:12px;width:100%;padding:12px 0;background:none;border:0;border-bottom:1px solid var(--line);color:var(--ink);font:inherit;text-align:left;cursor:pointer}
.row:hover{background:var(--panel)}
.nm{font-weight:600}.sym{color:var(--mute);font-size:13px;margin-left:8px;font-weight:400}
.px{font-variant-numeric:tabular-nums;font-weight:600;text-align:right}
.ch{font-variant-numeric:tabular-nums;text-align:right;font-weight:600}
.up{color:var(--up)}.down{color:var(--down)}
.row svg{width:100%;height:34px}
.big{padding:16px 0 22px;border-bottom:1px solid var(--line);background:var(--panel)}
.big svg{width:100%;height:220px;display:block}
.big small{display:flex;justify-content:space-between;color:var(--mute);font-size:12px;padding:6px 8px 0}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:40px 0 0}
.tabs button{border:1px solid var(--line);background:none;color:var(--mute);padding:6px 14px;font:600 14px var(--sans);cursor:pointer}
.tabs button[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.news{display:grid;grid-template-columns:repeat(2,1fr);gap:0 40px;margin-top:8px}
.lead{grid-column:1/-1;padding:28px 0;border-bottom:1px solid var(--line)}
.lead h2{font:800 clamp(28px,4.5vw,48px)/1.05 var(--sans);letter-spacing:-.03em;margin:10px 0 14px;max-width:22ch}
.lead p{font-size:19px;color:#cfd1d6;max-width:62ch;margin:0 0 14px}
.story{padding:20px 0;border-bottom:1px solid var(--line)}
.story h2{font:700 20px/1.25 var(--sans);letter-spacing:-.01em;margin:6px 0}
.story p{margin:0 0 10px;color:#b9bcc3;font-size:15px}
.meta{font-size:13px;color:var(--mute);display:flex;gap:14px;flex-wrap:wrap}.cat{color:var(--ink);font-weight:700}
a{color:var(--ink);text-underline-offset:4px}
footer{margin-top:36px;color:var(--mute);font-size:13px;max-width:80ch}
.ticker{position:sticky;top:0;z-index:10;background:var(--bg);border-bottom:1px solid var(--line);overflow:hidden;white-space:nowrap}
.track{display:inline-flex;animation:tk 90s linear infinite}
.ticker:hover .track{animation-play-state:paused}
.tki{padding:10px 22px;font-size:13px;font-variant-numeric:tabular-nums;border-right:1px solid var(--line)}
.tki b{margin-right:8px}
@keyframes tk{to{transform:translateX(-50%)}}
@media(prefers-reduced-motion:reduce){.track{animation:none}.ticker{overflow-x:auto}}
.views{display:flex;margin-top:22px;border-bottom:1px solid var(--line)}
.views button{background:none;border:0;border-bottom:3px solid transparent;color:var(--mute);padding:12px 0;margin-right:28px;font:700 18px var(--sans);cursor:pointer}
.views button[aria-pressed=true]{color:var(--ink);border-bottom-color:var(--ink)}
.tabs{margin-top:20px}
[hidden]{display:none!important}
@media(max-width:720px){.news{grid-template-columns:1fr}.row{grid-template-columns:1.4fr 1fr 1fr}.row svg{display:none}}
</style></head><body><div class="ticker" id="tk" aria-label="Market ticker"></div><div class="wrap">
<header><div><h1>DailyEconews</h1><div class="date" id="date"></div></div>
<div class="lang" role="group" aria-label="Language"><button data-l="pl" aria-pressed="true">PL</button><button data-l="en" aria-pressed="false">EN</button></div></header>
<nav class="views" id="views"></nav><section id="mk" hidden></section>
<div id="newsview"><nav class="tabs" id="chips"></nav><main class="news" id="feed"></main></div>
<footer id="foot"></footer></div>
<script>
const DATA=__DATA__;
const T={pl:{all:"Wszystko",src:"Źródło",open:"Czytaj oryginał",gen:"Wygenerowano",empty:"Brak wiadomości dla wybranego filtru.",
note:"Streszczenia wygenerowane przez AI wyłącznie na podstawie treści źródeł. Kursy: NBP (waluty do PLN), Yahoo Finance (pozostałe, ostatnie zamknięcie lub notowanie z chwili pobrania, mogą być opóźnione). Informacje nie są poradą inwestycyjną.",
views:{news:"Wiadomości",mk:"Rynki i wykresy"},d30:"ostatnie 30 dni",min:"min",max:"max",
g:{indices:"Indeksy",stocks:"Akcje",fx:"Waluty",commodities:"Surowce i krypto"},
cats:{markets:"Rynki",central_banks:"Banki centralne",currencies:"Waluty",commodities:"Surowce",macro:"Makroekonomia",business:"Biznes"}},
en:{all:"All",src:"Source",open:"Read original",gen:"Generated",empty:"No stories for this filter.",
note:"Summaries are AI-generated strictly from the source text. Rates: NBP (currencies vs PLN), Yahoo Finance (others, last close or quote at fetch time, may be delayed). Not investment advice.",
views:{news:"News",mk:"Markets & charts"},d30:"last 30 days",min:"min",max:"max",
g:{indices:"Indices",stocks:"Stocks",fx:"Currencies",commodities:"Commodities & crypto"},
cats:{markets:"Markets",central_banks:"Central banks",currencies:"Currencies",commodities:"Commodities",macro:"Macro",business:"Business"}}};
let lang=localStorage.getItem("lang")||"pl",cat="all",open=null,view="news";
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const loc=()=>lang==="pl"?"pl-PL":"en-GB";
const fmt=n=>n.toLocaleString(loc(),{minimumFractionDigits:2,maximumFractionDigits:n<10?4:2});
function path(s,w,h,pad){const mn=Math.min(...s),mx=Math.max(...s),r=(mx-mn)||1;
return s.map((v,i)=>`${i?"L":"M"}${(pad+i*(w-2*pad)/(s.length-1||1)).toFixed(1)} ${(h-pad-(v-mn)/r*(h-2*pad)).toFixed(1)}`).join("");}
function spark(m){const c=m.change>=0?"var(--up)":"var(--down)";return `<svg viewBox="0 0 120 34" preserveAspectRatio="none"><path d="${path(m.series,120,34,3)}" fill="none" stroke="${c}" stroke-width="1.6" vector-effect="non-scaling-stroke"/></svg>`}
function big(m,t){const c=m.change>=0?"var(--up)":"var(--down)",p=path(m.series,800,220,14);
return `<div class="big"><svg viewBox="0 0 800 220" preserveAspectRatio="none"><path d="${p}L786 206L14 206Z" fill="${c}" opacity=".10"/><path d="${p}" fill="none" stroke="${c}" stroke-width="2" vector-effect="non-scaling-stroke"/></svg>
<small><span>${t.d30}</span><span>${t.min} ${fmt(Math.min(...m.series))} · ${t.max} ${fmt(Math.max(...m.series))}</span></small></div>`}
function markets(t){const M=(DATA.markets||[]).filter(m=>m.series&&m.series.length>1);if(!M.length)return"";
return ["indices","stocks","fx","commodities"].map(g=>{const L=M.filter(m=>m.group===g);if(!L.length)return"";
return `<h3>${t.g[g]}</h3>`+L.map(m=>{const up=m.change>=0,k=m.symbol;
return `<button class="row" data-m="${esc(k)}" aria-expanded="${open===k}"><span class="nm">${esc(m.name)}<span class="sym">${esc(m.symbol)}</span></span><span class="px">${fmt(m.price)}${m.unit?" "+m.unit:""}</span><span class="ch ${up?"up":"down"}">${up?"+":""}${m.change.toFixed(2)}%</span>${spark(m)}</button>${open===k?big(m,t):""}`}).join("")}).join("")}
function render(){const t=T[lang];document.documentElement.lang=lang;
document.querySelectorAll(".lang button").forEach(b=>b.setAttribute("aria-pressed",b.dataset.l===lang));
document.getElementById("date").textContent=new Date(DATA.generated).toLocaleDateString(loc(),{weekday:"long",day:"numeric",month:"long",year:"numeric"});
const MK=(DATA.markets||[]).filter(m=>m.series&&m.series.length>1);
document.getElementById("views").innerHTML=["news",...(MK.length?["mk"]:[])].map(v=>`<button data-v="${v}" aria-pressed="${v===view}">${t.views[v]}</button>`).join("");
document.getElementById("mk").hidden=view!=="mk";document.getElementById("newsview").hidden=view!=="news";
document.getElementById("mk").innerHTML=markets(t);
const tk=MK.map(m=>`<span class="tki"><b>${esc(m.name)}</b>${fmt(m.price)} <span class="${m.change>=0?"up":"down"}">${m.change>=0?"▲":"▼"} ${Math.abs(m.change).toFixed(2)}%</span></span>`).join("");
const tkEl=document.getElementById("tk");tkEl.hidden=!MK.length;tkEl.innerHTML=`<div class="track" style="animation-duration:${Math.max(40,MK.length*6)}s">${tk}${tk}</div>`;
const cats=["all",...new Set(DATA.stories.map(s=>s.category))];
document.getElementById("chips").innerHTML=cats.map(c=>`<button aria-pressed="${c===cat}" data-c="${c}">${c==="all"?t.all:(t.cats[c]||c)}</button>`).join("");
const list=DATA.stories.filter(s=>cat==="all"||s.category===cat);
document.getElementById("feed").innerHTML=list.length?list.map((s,i)=>{const lead=i===0&&cat==="all";
return `<article class="${lead?"lead":"story"}"><div class="meta"><span class="cat">${t.cats[s.category]||s.category}</span><span>${t.src}: ${esc(s.source)}</span><span>${new Date(s.date).toLocaleString(loc(),{dateStyle:"medium",timeStyle:"short"})}</span></div>
<h2>${esc(s["title_"+lang])}</h2><p>${esc(s["summary_"+lang])}</p><a href="${esc(s.url)}" target="_blank" rel="noopener">${t.open}</a></article>`}).join(""):`<p>${t.empty}</p>`;
document.getElementById("foot").textContent=t.note+" "+t.gen+": "+new Date(DATA.generated).toLocaleString(loc());}
document.addEventListener("click",e=>{const l=e.target.closest(".lang button"),c=e.target.closest("#chips button"),m=e.target.closest(".row"),v=e.target.closest("#views button");
if(l){lang=l.dataset.l;try{localStorage.setItem("lang",lang)}catch(_){}}if(c)cat=c.dataset.c;if(m)open=open===m.dataset.m?null:m.dataset.m;if(v)view=v.dataset.v;if(l||c||m||v)render()});
render();
</script></body></html>
"""

def main():
    HOME.mkdir(parents=True, exist_ok=True)
    if os.environ.get("SCHEDULED"):
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Europe/Warsaw"))
        if now.hour < 8 or (HOME / "archive" / f"{now:%Y-%m-%d}.html").exists():
            print("Pomijam: jeszcze nie 8:00 w Warszawie albo dzisiejsza strona już istnieje.")
            return
    markets = fetch_markets()
    since = datetime.now(timezone.utc) - timedelta(hours=30)
    items, failed = [], []
    for name, url in SOURCES:
        try:
            items += fetch_feed(name, url, since)
        except Exception as e:
            failed.append(f"{name}: {e}")
    if failed:
        print("Nie udało się pobrać:\n  " + "\n  ".join(failed))
    if not items:
        sys.exit("Brak świeżych artykułów.")
    picked = ask_claude(items, api_key())
    stories = []
    for p in picked:
        src = items[p["id"]]  # link i źródło zawsze pochodzą z oryginału, nie z AI
        stories.append({**{k: p[k] for k in ("category", "title_pl", "title_en", "summary_pl", "summary_en")},
                        "source": src["source"], "url": src["url"], "date": src["date"]})
    data = {"generated": datetime.now().astimezone().isoformat(), "stories": stories, "markets": markets}
    (HOME / "archive").mkdir(parents=True, exist_ok=True)
    out = PAGE.replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    (HOME / "index.html").write_text(out, encoding="utf-8")
    (HOME / "archive" / f"{datetime.now(__import__("zoneinfo").ZoneInfo("Europe/Warsaw")):%Y-%m-%d}.html").write_text(out, encoding="utf-8")
    if not CI:
      subprocess.run(["osascript", "-e", f'display notification "{len(stories)} / DailyEconews" with title "DailyEconews"'])
    if not CI and "--no-open" not in sys.argv:
        subprocess.run(["open", str(HOME / "index.html")])
    print(f"Gotowe: {len(stories)} wiadomości.")

if __name__ == "__main__":
    main()
