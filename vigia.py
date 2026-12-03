"""
QuackVoo Vigia 👀 — roda a cada ~15 min (GitHub Actions) e cuida do que não pode esperar a busca completa:

  • comandos do Telegram (/status, /agora, /buscar, /comprei, /alvo, /pausar…)
  • promoções dos blogs de passagem que falam dos seus destinos (grátis)
  • checagem rápida a cada 2 h só nos dias mais baratos (gasta pouco da Apify)
  • rede de segurança de 24 h depois que você compra (regra da ANAC)
  • saúde: refaz a busca se o GitHub pular o horário, avisa se a Apify/SerpAPI estiver acabando

Uso:  python vigia.py            (normal)
      python vigia.py --tudo     (ignora os intervalos e faz todas as tarefas agora)
"""
import json, os, re, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

import analise as A
import avisos
import fontes
import inteligencia as I
import promos
import radar
from statistics import median
import ofertas
import barcos
import aeroportos
import app_quack

AQUI = Path(__file__).parent
HIST, VIGIA, ROTAS = AQUI / "dados" / "historico.json", AQUI / "dados" / "vigia.json", AQUI / "rotas.yaml"
WF = AQUI / ".github" / "workflows" / "quackvoo.yml"
APIFY, SERP = os.getenv("APIFY_TOKEN", ""), os.getenv("SERPAPI_KEY", "")
CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
REPO, GH_TOKEN = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_TOKEN", "")
BRT = timezone(timedelta(hours=-3))
TUDO = "--tudo" in sys.argv
AGORA = datetime.now(timezone.utc)
HOJE = AGORA.astimezone(BRT).date()
VERSAO_COMANDOS = 8
NOME_BOT = "Xaropinho das viagens"
WORKER = os.getenv("WORKER_URL", "https://quackvoo.quackvoo-neto.workers.dev")

cfg = yaml.safe_load(ROTAS.read_text(encoding="utf-8")) or {}
cfg.setdefault("rotas", []); cfg.setdefault("avisos", {})
AV = cfg["avisos"]
hist = json.loads(HIST.read_text()) if HIST.exists() else {}
try:
    est = json.loads(VIGIA.read_text()) if VIGIA.exists() else {}
except ValueError:
    est = {}
mudou_rotas = False


# ---------------------------------------------------------------- utilidades
def iso(dt: datetime) -> str: return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
def de_iso(s: str) -> datetime: return datetime.fromisoformat(s)
def minutos_desde(chave: str) -> float:
    return 1e9 if not est.get(chave) else (AGORA - de_iso(est[chave])).total_seconds() / 60
def hora_br(s: str) -> str: return de_iso(s).astimezone(BRT).strftime("%d/%m %H:%M")


def enviar(texto, botoes=None, forte=False, app=None):
    """Som só quando importa; de madrugada só promoção forte toca.
    app="voo"|"barco"|"promo"|"sistema": é um aviso (não resposta de comando) e vai também pro app Quack Viagem."""
    if app and AV.get("app", True) is not False:
        try:
            r = app_quack.enviar([app_quack.html_para_aviso(texto, botoes, app)])
            if r: print("app:", r)
        except Exception as e:
            print("app falhou:", e)
    if app and AV.get("telegram") is False:
        return  # Telegram desligado: os avisos ficam só no app
    urgente = texto.startswith("🛟") or "🔥" in texto
    silencioso = not forte or (avisos.hora_silenciosa() and not urgente)
    try:
        avisos.mensagem(texto, botoes, silencioso=silencioso)
    except Exception as e:
        print("Telegram falhou:", e)


def ativas():
    return [(i, r) for i, r in enumerate(cfg["rotas"], 1) if r.get("ativa") is not False]


def github(metodo, caminho, **kw):
    if not (REPO and GH_TOKEN):
        raise RuntimeError("sem GITHUB_TOKEN (só funciona dentro do GitHub Actions)")
    r = requests.request(metodo, f"https://api.github.com/repos/{REPO}/{caminho}", timeout=30,
                         headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"GitHub {r.status_code}: {r.text[:150]}")
    return r.json() if r.text else {}


def disparar_busca(forcar: bool) -> None:
    github("POST", "actions/workflows/quackvoo.yml/dispatches", json={"ref": "main", "inputs": {"forcar": "true" if forcar else "false"}})


def busca_rodando() -> bool:
    try:
        runs = github("GET", "actions/workflows/quackvoo.yml/runs?per_page=3").get("workflow_runs", [])
        return any(x["status"] in ("queued", "in_progress", "waiting", "pending") for x in runs)
    except Exception:
        return False


def preco_ref(r: dict, h: dict) -> tuple[float | None, float | None]:
    """(última referência, recorde) considerando a busca completa e o que o vigia já avisou depois dela."""
    ult = h["execucoes"][-1]["melhor"] if h.get("execucoes") else None
    rec = h.get("recorde", {}).get("preco")
    al = est.get("rapida", {}).get(r["nome"], {}).get("alertou")
    if al and al.get("quando", "") > h.get("ultima_iso", ""):
        ult = min(x for x in (ult, al["preco"]) if x)
        rec = min(x for x in (rec, al["preco"]) if x)
    return ult, rec


def cal_atual(r: dict) -> dict:
    """Calendário mais recente: o da busca completa, atualizado pela checagem rápida."""
    h = hist.get(r["nome"], {})
    cal = {k: {"preco": v} for k, v in (h.get("ultimo_cal") or {}).items() if k > HOJE.isoformat()}
    rap = est.get("rapida", {}).get(r["nome"], {})
    if rap.get("quando", "") > h.get("ultima_iso", ""):
        for k, v in (rap.get("precos") or {}).items():
            if k in cal: cal[k] = {"preco": v}
    return cal


def link_dia(r: dict, dia: str) -> str:
    n = int(r.get("noites") or 0)
    return fontes.url_google(r["origem"], r["destino"], dia, A.mais(dia, n) if n else None)


# ---------------------------------------------------------------- 1. checagem rápida
def agrupar(dias: list[str], folga=5, maximo=4) -> list[tuple[str, str]]:
    dias = sorted(dias)
    grupos = []
    for k in dias:
        if grupos and (A.d(k) - A.d(grupos[-1][-1])).days <= folga:
            grupos[-1].append(k)
        else:
            grupos.append([k])
    while len(grupos) > maximo:  # junta os dois grupos mais próximos
        i = min(range(len(grupos) - 1), key=lambda j: (A.d(grupos[j + 1][0]) - A.d(grupos[j][-1])).days)
        grupos[i:i + 2] = [grupos[i] + grupos[i + 1]]
    return [(g[0], g[-1]) for g in grupos]


def checagem_rapida():
    if AV.get("checagem_rapida") is False:
        return
    intervalo = float(AV.get("rapida_horas", 2)) * 60 - 10
    if not TUDO and minutos_desde("rapida_t") < intervalo:
        return
    # só a fonte grátis: cada rodada na Apify tem custo mínimo, e checar de 2 em 2 h esgotava a cota do mês
    fonte = "apify" if AV.get("rapida_apify") is True else "fli"
    est["rapida_t"] = iso(AGORA)
    for _, r in ativas():
        if int(r.get("buscas_por_dia") or 2) == 1:
            continue
        h = hist.get(r["nome"], {})
        cal = cal_atual(r)
        if not cal:
            continue
        top = sorted(cal, key=lambda k: cal[k]["preco"])[:8]
        novos = {}
        try:
            for ini, fim in agrupar(top):
                novos.update(fontes.calendario(r["origem"], r["destino"], ini, fim, r.get("adultos", 1), int(r.get("noites") or 0) or None, APIFY, fonte))
        except fontes.ErroFonte as e:
            print("rápida:", r["nome"], e); continue
        if not novos:
            continue
        rap = est.setdefault("rapida", {}).setdefault(r["nome"], {})
        rap.update(quando=iso(AGORA), precos={k: v["preco"] for k, v in novos.items()})
        for k, v in novos.items():
            cal[k] = {"preco": v["preco"]}
        dia, info = min(novos.items(), key=lambda kv: kv[1]["preco"])
        p = info["preco"]
        ult, rec = preco_ref(r, h)
        print(f"⚡ {r['nome']}: {A.reais(p)} em {dia} (ref {ult}, recorde {rec})")
        motivos = []
        alvo = r.get("preco_alvo")
        if alvo and p <= alvo and not h.get("avisou_alvo") and not (ult and ult <= alvo):
            motivos.append(f"🎯 Abaixo do seu alvo de {A.reais(alvo)}")
        if rec and p < rec:
            motivos.append(f"🏆 Menor preço já visto (antes {A.reais(rec)})")
        elif ult and p <= ult * (1 - r.get("queda_minima", 5) / 100):
            motivos.append(f"📉 Caiu {round((1 - p / ult) * 100)}% desde a última olhada ({A.reais(ult)})")
        v = I.veredito(p, cal, h, r)
        if not motivos and v["nivel"] == "promo" and p not in (h.get("promo_avisada"), rap.get("promo_avisada")):
            motivos.append(f"🔥 Promoção forte: {round(v['desconto'] * 100)}% abaixo do normal")
        if not motivos:
            continue
        if v["nivel"] == "promo": rap["promo_avisada"] = p
        rap["alertou"] = {"preco": p, "dia": dia, "quando": iso(AGORA)}
        outros = sorted((x for x in novos.items() if x[0] != dia), key=lambda kv: kv[1]["preco"])[:3]
        texto = (f"⚡ <b>Checagem rápida</b> · {r['nome']}\n<b>{A.reais(p)}</b> saindo <b>{A.br(dia)}</b>\n" + "\n".join(motivos)
                 + f"\n\n{v['emoji']} <b>{v['rotulo']}</b> — {v['conselho']}\n<i>{' · '.join(v['detalhes'])}</i>")
        if outros:
            texto += "\n\nOutros dias agora: " + " · ".join(f"{A.d(k).strftime('%d/%m')} {A.reais(x['preco'])}" for k, x in outros)
        botoes = [[(f"🔎 Abrir {A.br(dia)} no Google Voos", info.get("url") or link_dia(r, dia))],
                  [(f"🔁 {t}", u) for t, u in I.links_comparar(r["origem"], r["destino"], dia, int(r.get("noites") or 0), r.get("adultos", 1))]]
        enviar(texto, botoes, forte=I.forte(motivos, v), app="voo")


# ---------------------------------------------------------------- 2. promoções dos blogs
def vigiar_promos():
    if AV.get("promos") is False or not ativas():
        return
    if not TUDO and minutos_desde("promos_t") < 25:
        return
    est["promos_t"] = iso(AGORA)
    extras = AV.get("palavras_promo") or []
    if isinstance(extras, str): extras = [x.strip() for x in extras.split(",")]
    origens = [] if AV.get("radar") is False else (AV.get("radar_origens") or radar.ORIGENS_PADRAO)
    achados, erros = promos.buscar([r for _, r in ativas()], extras, origens=origens)
    for e in erros: print("promo:", e)
    vistos = est.setdefault("promos_vistos", [])
    primeira_vez = not vistos and not est.get("promos_iniciado")
    est["promos_iniciado"] = True
    novos, titulos = [], set()
    for p in achados:
        chave = promos.sem_acento(p["titulo"])[:60]
        if p["link"] in vistos or chave in titulos or chave in est.get("promos_titulos", []):
            continue
        titulos.add(chave); novos.append(p)
    est["promos_titulos"] = (est.get("promos_titulos", []) + sorted(titulos))[-300:]
    for p in achados:
        if p["link"] not in vistos: vistos.append(p["link"])
    est["promos_vistos"] = vistos[-400:]
    if primeira_vez:  # não despeja o arquivo todo: só o que saiu nas últimas 12 h
        novos = [p for p in novos if p["quando"] and AGORA - p["quando"] < timedelta(hours=12)]
    recentes = est.setdefault("promos_recentes", [])
    novos = sorted(novos, key=lambda x: not x["estrela"])
    novos = [x for x in novos if x["estrela"]][:5] + [x for x in novos if not x["estrela"]][:2]  # o resto fica no /promos
    for p in novos:
        recentes.insert(0, {"titulo": p["titulo"], "link": p["link"], "fonte": p["fonte"], "quando": iso(p["quando"] or AGORA), "pacote": p.get("pacote")})
        tipo = "📦 Pacote" if p.get("pacote") else "🏷️ Promoção"
        titulo = p["titulo"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        texto = (f"{tipo} · <i>{p['fonte']}</i>{' ⭐' if p['estrela'] else ''}\n<b>{titulo}</b>\n"
                 + (f"💰 {p['preco']}\n" if p.get("preco") else "")
                 + f"<i>{' · '.join(p['rotas'])}</i>\n<i>Promoção postada costuma durar poucas horas: confira as datas lá.</i>")
        enviar(texto, [[("Abrir a postagem", p["link"])]], forte=p["estrela"], app="promo")
    est["promos_recentes"] = recentes[:20]


# ---------------------------------------------------------------- 3. rede de segurança pós-compra
def vigiar_compras():
    compras = est.get("compras", [])
    restantes = []
    for c in compras:
        r = next((x for x in cfg["rotas"] if x["nome"] == c["rota"]), None)
        if not r:
            continue
        if AGORA >= de_iso(c["ate"]):
            enviar(f"⏱️ Acabou o prazo de 24 h da compra de <b>{c['rota']}</b> ({A.br(c['dia'])}, {A.reais(c['preco'])}). "
                   f"{'Não achei preço menor: você comprou bem! 👏' if not c.get('menor_avisado') else 'Espero que tenha aproveitado a queda.'}\n"
                   f"Se não precisa mais vigiar essa rota: /pausar {cfg['rotas'].index(r) + 1}", app="sistema")
            continue
        restantes.append(c)
        if not TUDO and c.get("checado") and (AGORA - de_iso(c["checado"])).total_seconds() < 55 * 60:
            continue
        c["checado"] = iso(AGORA)
        try:
            cal = fontes.calendario(r["origem"], r["destino"], c["dia"], c["dia"], r.get("adultos", 1), int(r.get("noites") or 0) or None, APIFY)
        except fontes.ErroFonte as e:
            print("compra:", e); continue
        if c["dia"] not in cal:
            continue
        p = cal[c["dia"]]["preco"]
        limite = c["preco"] - max(30, c["preco"] * 0.03)
        if p <= limite and p < c.get("menor_avisado", 1e12):
            c["menor_avisado"] = p
            pode = (A.d(c["dia"]) - A.d(c["criado"][:10])).days >= 7
            texto = (f"🛟 <b>Caiu depois que você comprou!</b>\n{c['rota']} · {A.br(c['dia'])}\n"
                     f"Agora: <b>{A.reais(p)}</b> · você pagou {A.reais(c['preco'])} → <b>economia de {A.reais(c['preco'] - p)}</b>\n\n"
                     + ("Pela regra da ANAC, dá pra desistir <b>sem custo</b> até " + hora_br(c["ate"]) + " (compra feita com 7+ dias de antecedência). "
                        "Compre a nova primeiro, depois cancele a antiga no site da cia." if pode else
                        "⚠️ A compra foi a menos de 7 dias do voo: a desistência grátis da ANAC não vale. Veja a regra de reembolso da tarifa."))
            enviar(texto, [[("🔎 Ver no Google Voos", cal[c["dia"]]["url"])]], forte=True, app="voo")
    est["compras"] = restantes


# ---------------------------------------------------------------- 4. saúde do monitor e créditos
def horarios_agendados() -> list[tuple[int, int]]:
    try:
        return [(int(h), int(m)) for m, h in re.findall(r'cron:\s*"(\d+)\s+(\d+)\s+\*\s+\*\s+\*"', WF.read_text())]
    except OSError:
        return []


def saude():
    ultima = hist.get("_meta", {}).get("ultima")
    ult_dt = de_iso(ultima) if ultima else None
    # a. o GitHub pulou a busca agendada? dispara de novo
    for h, m in horarios_agendados():
        for dias_atras in (0, 1):
            alvo = datetime.combine(AGORA.date() - timedelta(days=dias_atras), datetime.min.time(), timezone.utc).replace(hour=h, minute=m)
            if timedelta(minutes=35) <= AGORA - alvo <= timedelta(hours=5) and (not ult_dt or ult_dt < alvo):
                if est.get("redisparo") == iso(alvo) or busca_rodando():
                    continue
                try:
                    disparar_busca(False)
                    est["redisparo"] = iso(alvo)
                    print("busca agendada não rodou: disparei de novo")
                except Exception as e:
                    print("redisparo falhou:", e)
    # b. parado há muito tempo
    if ult_dt and AGORA - ult_dt > timedelta(hours=30) and est.get("aviso_parado") != ultima:
        est["aviso_parado"] = ultima
        enviar(f"🩺 O monitor não completa uma busca desde {hora_br(ultima)}. Veja a aba Actions do repositório (algum erro de token?).", forte=True, app="sistema")
    # c. erros da última busca (token recusado, crédito acabou…)
    erros = hist.get("_meta", {}).get("erros") or []
    if erros and est.get("aviso_erros") != erros:
        est["aviso_erros"] = erros
        enviar("⚠️ A última busca teve problema:\n• " + "\n• ".join(erros[:5]), forte=True, app="sistema")
    # d. créditos (a cada 6 h)
    if TUDO or minutos_desde("creditos_t") > 360:
        est["creditos_t"] = iso(AGORA)
        uso = fontes.apify_uso(APIFY)
        if uso:
            est["apify"] = uso
            nivel = "95" if uso["pct"] >= 0.95 else "80" if uso["pct"] >= 0.8 else None
            chave = f"{HOJE:%Y-%m}-{nivel}"
            if nivel and est.get("aviso_apify") != chave:
                est["aviso_apify"] = chave
                enviar(f"💳 Apify: já usou US$ {uso['usado']:.2f} de US$ {uso['limite']:.2f} grátis deste mês ({uso['pct']:.0%}). "
                       + ("A checagem rápida passa a usar só a fonte grátis (Fli) até o mês virar; em rotas que o Fli não cobre, ela fica parada." if uso["pct"] >= 0.85
                          else "Se passar de 85%, a checagem rápida troca sozinha pra fonte grátis (Fli)."), forte=True, app="sistema")
        sr = fontes.serp_restante(SERP)
        if sr is not None:
            est["serp_restante"] = sr
            if sr < 15 and est.get("aviso_serp") != f"{HOJE:%Y-%m}":
                est["aviso_serp"] = f"{HOJE:%Y-%m}"
                enviar(f"💳 SerpAPI: restam só {sr} buscas neste mês. Os horários dos voos e a opinião do Google podem faltar nos avisos.", app="sistema")


# ---------------------------------------------------------------- 5. comandos do Telegram
AJUDA = """<b>Xaropinho das viagens</b> 🐭
Toque em /menu: tem botão pra tudo (avião, barco e lancha, promoções).

<b>Se preferir digitar</b>
/status · /agora · /promos · /radar
/buscar MAO VVI 29/05 [05/06] — preço de uma data
/alvo 1 1800 · /pausar 1 7 · /ativar 1
/comprei 1 1172 29/05 — vigia 24 h depois da compra
/barco Oriximiná Santarém [12/12] — ou só escreva <code>Oriximiná Santarém</code>
/vigiarbarco Oriximiná Santarém · /barcos · /pararbarco 1
/agenda — contatos de lanchas (WhatsApp)"""

COMANDOS_MENU = [("menu", "Menu com botões"), ("status", "Preços de avião agora"), ("barco", "Barco/lancha: /barco Oriximiná Santarém"),
                 ("promos", "Últimas promoções"), ("ajuda", "Comandos digitados")]


def data_arg(s: str) -> str:
    s = s.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", s)
    if not m:
        raise ValueError(f"não entendi a data “{s}” (use 29/05 ou 29/05/2027)")
    d, mth, a = int(m.group(1)), int(m.group(2)), m.group(3)
    if a:
        ano = int(a) + (2000 if len(a) == 2 else 0)
    else:
        ano = HOJE.year if date(HOJE.year, mth, d) >= HOJE else HOJE.year + 1
    return date(ano, mth, d).isoformat()


def preco_arg(s: str) -> float:
    s = s.replace("R$", "").strip()
    if "," in s: s = s.replace(".", "").replace(",", ".")
    else: s = s.replace(".", "")
    return float(s)


def rota_arg(args: list[str]) -> tuple[int, dict, list[str]]:
    """Primeiro argumento é o número da rota; se só existe uma rota, pode faltar."""
    n = len(cfg["rotas"])
    if not n:
        raise ValueError("você ainda não tem rotas: use /nova")
    if args and args[0].isdigit() and 1 <= int(args[0]) <= n:
        return int(args[0]), cfg["rotas"][int(args[0]) - 1], args[1:]
    if n == 1:
        return 1, cfg["rotas"][0], args
    if args and args[0].isdigit() and int(args[0]) <= 50:
        raise ValueError(f"não tenho a rota {args[0]}: você tem {n} (veja /rotas)")
    raise ValueError(f"diga o número da rota, de 1 a {n} (veja /rotas)")


def resumo_rota(i: int, r: dict) -> str:
    h = hist.get(r["nome"], {})
    tipo = f"ida e volta, {r['noites']} noites" if r.get("noites") else "só ida"
    linha = f"<b>{i}. {r['nome']}</b>{' ⏸️ pausada' if r.get('ativa') is False else ''}\n{r['origem']}→{r['destino']} · {tipo} · {A.br(str(r['ida_entre'][0]))} a {A.br(str(r['ida_entre'][1]))}"
    if r.get("preco_alvo"): linha += f" · alvo {A.reais(r['preco_alvo'])}"
    cal = cal_atual(r)
    if cal:
        dia = min(cal, key=lambda k: cal[k]["preco"]); p = cal[dia]["preco"]
        v = I.veredito(p, cal, h, r)
        linha += f"\nAgora: <b>{A.reais(p)}</b> em {A.br(dia)} · {v['emoji']} {v['rotulo']}"
    if h.get("recorde"):
        linha += f"\nRecorde: {A.reais(h['recorde']['preco'])} (visto {A.d(h['recorde']['visto']).strftime('%d/%m')})"
    return linha


def salvar_rotas():
    global mudou_rotas
    mudou_rotas = True
    ROTAS.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")


def cmd(texto: str) -> None:
    partes = texto.strip().split()
    c = partes[0].split("@")[0].lower().lstrip("/")
    args = partes[1:]
    try:
        if c in ("start", "ajuda", "help"):
            enviar(AJUDA)
        elif c == "status":
            blocos = "\n\n".join(resumo_rota(i, r) for i, r in enumerate(cfg["rotas"], 1)) or "Nenhuma rota ainda. Use /nova."
            info = []
            meta = hist.get("_meta", {})
            if meta.get("ultima"): info.append(f"🕐 Última busca completa: {hora_br(meta['ultima'])}")
            hs = horarios_agendados()
            if hs: info.append("📅 Buscas completas: " + " e ".join(f"{(h - 3) % 24:02d}:{m:02d}" for h, m in hs)
                               + (f" · checagem rápida a cada {AV.get('rapida_horas', 2)} h" if AV.get("checagem_rapida") is not False else ""))
            if est.get("apify"): info.append(f"💳 Apify: US$ {est['apify']['usado']:.2f} de {est['apify']['limite']:.0f} ({est['apify']['pct']:.0%})")
            if est.get("serp_restante") is not None: info.append(f"💳 SerpAPI: {est['serp_restante']} buscas restantes")
            for cpr in est.get("compras", []):
                info.append(f"🛟 Vigiando compra: {cpr['rota']} {A.br(cpr['dia'])} {A.reais(cpr['preco'])} até {hora_br(cpr['ate'])}")
            enviar(blocos + ("\n\n" + "\n".join(info) if info else ""))
        elif c == "rotas":
            enviar("\n\n".join(resumo_rota(i, r) for i, r in enumerate(cfg["rotas"], 1)) or "Nenhuma rota. Use /nova.")
        elif c == "agora":
            if busca_rodando():
                enviar("🔎 Já tem uma busca rodando: o relatório chega em poucos minutos.")
            else:
                disparar_busca(True)
                enviar("🔎 Buscando agora! O relatório completo chega em ~3–5 min.")
        elif c in ("pausar", "ativar"):
            i, r, resto = rota_arg(args)
            r.pop("pausada_ate", None)
            if c == "pausar" and resto and resto[0].isdigit():
                ate = HOJE + timedelta(days=int(resto[0]))
                r["pausada_ate"] = ate.isoformat()
                salvar_rotas()
                enviar(f"⏸️ Pausei a rota {i} ({r['nome']}) até {ate:%d/%m}. Ela volta sozinha. Pra voltar antes: /ativar {i}")
            else:
                r["ativa"] = c == "ativar"
                salvar_rotas()
                enviar(f"{'▶️ Reativei' if c == 'ativar' else '⏸️ Pausei'} a rota {i}: {r['nome']}.")
        elif c == "alvo":
            i, r, resto = rota_arg(args)
            if not resto: raise ValueError("diga o valor: /alvo 1 1800")
            r["preco_alvo"] = round(preco_arg(resto[0]))
            salvar_rotas()
            enviar(f"🎯 Alvo da rota {i} agora é {A.reais(r['preco_alvo'])}. Te aviso quando chegar lá.")
        elif c == "buscar":
            if len(args) < 3: raise ValueError("use: /buscar MAO VVI 29/05 [volta 05/06]")
            o, dst, ida = args[0].upper(), args[1].upper(), data_arg(args[2])
            volta = data_arg(args[3]) if len(args) > 3 else None
            v = fontes.detalhes_voo(o, dst, ida, 1, SERP, volta)
            if not v or not v.get("preco"):
                enviar(f"Não achei voos {o}→{dst} em {A.br(ida)}." + ("" if SERP else " (falta a SerpAPI)")); return
            g = v.get("google", {})
            nivel = {"low": "🟢 <b>Preço baixo</b>", "typical": "🟡 <b>Preço normal</b>", "high": "🔴 <b>Preço alto</b>"}.get(g.get("nivel"), "")
            L = [f"✈️ <b>{o} → {dst}</b>", f"<i>{A.br(ida)}" + (f" a {A.br(volta)} · ida e volta" if volta else " · só ida") + " · 1 adulto</i>", "",
                 f"💚 <b>Melhor: <a href=\"{v['url']}\">{A.reais(v['preco'])}</a></b> · {v['cia']}",
                 f"      └ {v['saida'][-5:]} → {v['chegada'][-5:]} · " + ("direto" if not v["paradas"] else f"{v['paradas']} parada(s)")]
            if nivel or g.get("faixa"):
                L.append((nivel + " · " if nivel else "") + (f"normal é {A.reais(g['faixa'][0])}–{A.reais(g['faixa'][1])}" if g.get("faixa") else ""))
            L += ["", "<i>Toque no preço pra abrir no Google Voos</i>"]
            noites = (A.d(volta) - A.d(ida)).days if volta else 0
            sites = [(t, u) for t, u in I.links_comparar(o, dst, ida, noites, 1)]
            enviar("\n".join(L), [sites[i:i + 3] for i in range(0, len(sites), 3)] + [[("✈️ Avião", "m:av"), ("🏠 Menu", "m")]])
        elif c == "barco":
            o, d, dia = trecho_arg(args)
            saidas = barcos.proximos(o, d, 3 if dia else 7, dia, paradas=True)
            enviar(barcos.texto(o, d, saidas, cfg.get("agenda")))
        elif c == "vigiarbarco":
            o, d, _ = trecho_arg(args)
            lista = cfg.setdefault("barcos", [])
            if any(b["de"] == o and b["para"] == d for b in lista):
                enviar("Esse trecho já está sendo vigiado. Veja em /barcos"); return
            lista.append({"de": o, "para": d, "dias": 10})
            salvar_rotas()
            enviar(f"🚤 Vou vigiar <b>{barcos.nome(o)} → {barcos.nome(d)}</b> nos próximos 10 dias, a cada 3 h. "
                   "Te aviso quando abrir venda de uma saída nova ou o preço cair. Lista: /barcos")
        elif c == "barcos":
            lista = cfg.get("barcos") or []
            if not lista:
                enviar("Nenhum trecho de barco vigiado. Use /vigiarbarco Oriximiná Santarém"); return
            enviar("🚤 <b>Trechos de barco vigiados</b>\n" + "\n".join(f"{i}. {barcos.nome(b['de'])} → {barcos.nome(b['para'])}"
                   + (" ⏸️" if b.get("ativo") is False else "") for i, b in enumerate(lista, 1)) + "\n\nParar: /pararbarco 1 · Ver saídas: /barco Oriximiná Santarém")
        elif c == "pararbarco":
            lista = cfg.get("barcos") or []
            if not args or not args[0].isdigit() or not 1 <= int(args[0]) <= len(lista):
                raise ValueError("use /pararbarco 1 (veja o número em /barcos)")
            b = lista.pop(int(args[0]) - 1); salvar_rotas()
            enviar(f"Parei de vigiar {barcos.nome(b['de'])} → {barcos.nome(b['para'])}.")
        elif c == "agenda":
            ag = cfg.setdefault("agenda", [])
            if args and args[0] == "add" and len(args) >= 5:
                fone, de, para, nome_c = re.sub(r"\D", "", args[1]), barcos.slug(args[2]), args[3], " ".join(args[4:])
                c_ = {"nome": nome_c[:60], "whatsapp": fone, "de": de}
                if para != "-": c_["para"] = barcos.slug(para)
                if not any(x.get("whatsapp") == fone and x.get("de") == de and x.get("para") == c_.get("para") for x in ag):
                    ag.append(c_); salvar_rotas()
                return  # o Worker já confirmou na hora
            if args and args[0] in ("apagar", "del") and len(args) > 1 and args[1].isdigit() and 1 <= int(args[1]) <= len(ag):
                x = ag.pop(int(args[1]) - 1); salvar_rotas()
                enviar(f"🗑 Tirei {x['nome']} da agenda.", [[("📒 Agenda", "m:ag"), ("🏠 Menu", "m")]]); return
            enviar("📒 <b>Agenda de lanchas</b>\n" + ("\n".join(f"{i}. {x['nome']} · {barcos.nome(x['de'])}" + (f" ↔ {barcos.nome(x['para'])}" if x.get("para") else "")
                   + f" · <a href=\"{barcos.wa(x['whatsapp'])}\">WhatsApp</a>" for i, x in enumerate(ag, 1)) or "Vazia.")
                   + "\n\nAdicionar: escreva <code>Lancha Fulano, 93 99999-9999, Oriximiná, Santarém</code>")
        elif c == "radar":
            txt = radar.texto_resumo(est)
            enviar(txt or "🌴 O Radar do Norte ainda não rodou. A primeira varredura sai em até 4 h.")
        elif c == "promos":
            rec = est.get("promos_recentes", [])
            enviar("🏷️ <b>Últimas promoções que achei</b>\n" + ("\n".join(f"• <a href=\"{p['link']}\">{p['titulo']}</a> ({p['fonte']}, {hora_br(p['quando'])})" for p in rec[:8])
                                                           or "Nenhuma ainda pros seus destinos."))
        elif c == "comprei":
            i, r, resto = rota_arg(args)
            if not resto: raise ValueError("use: /comprei 1 1172 29/05")
            preco = preco_arg(resto[0])
            cal = cal_atual(r)
            dia = data_arg(resto[1]) if len(resto) > 1 else (min(cal, key=lambda k: cal[k]["preco"]) if cal else None)
            if not dia: raise ValueError("diga a data do voo: /comprei 1 1172 29/05")
            est.setdefault("compras", []).append({"rota": r["nome"], "preco": preco, "dia": dia, "criado": iso(AGORA), "ate": iso(AGORA + timedelta(hours=24))})
            enviar(f"🛟 Anotado: {r['nome']} em {A.br(dia)} por {A.reais(preco)}.\nVou checar de hora em hora até {hora_br(iso(AGORA + timedelta(hours=24)))}: "
                   "se cair, te aviso pra recomprar e desistir da antiga sem custo (regra da ANAC, compra com 7+ dias de antecedência).\n"
                   f"Quer parar de vigiar a rota? /pausar {i}")
        else:
            enviar("Não conheço esse comando. Mande /ajuda.")
    except Exception as e:
        enviar(f"⚠️ {e}")


def comandos():
    if est.get("comandos_v") != VERSAO_COMANDOS:
        try:
            avisos.tg("setMyCommands", {"commands": [{"command": a, "description": b} for a, b in COMANDOS_MENU]})
            for metodo, dados in (("setMyName", {"name": NOME_BOT}),
                                  ("setMyShortDescription", {"short_description": "Passagem de avião, barco e lancha no Norte: aviso de queda de preço e promoção."}),
                                  ("setMyDescription", {"description": "🐭 Xaropinho das viagens\nVigia passagens de avião e de barco/lancha (Yjara, Navegam) e promoções saindo do Norte. Toque em /menu."})):
                try: avisos.tg(metodo, dados)
                except Exception as e: print(metodo, e)
            est["comandos_v"] = VERSAO_COMANDOS
        except Exception as e:
            print("menu de comandos:", e)
    try:
        r = avisos.tg("getUpdates", {"offset": est.get("tg_offset", 0), "timeout": 0, "allowed_updates": ["message"]})
    except Exception as e:
        if "409" in str(e): return  # o Worker da Cloudflare já recebe os comandos na hora
        print("getUpdates:", e); return
    for u in r.get("result", []):
        est["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        if str(m.get("chat", {}).get("id")) != CHAT:
            continue  # só obedece ao seu chat
        t = (m.get("text") or "").strip()
        if t.startswith("/"):
            print("comando:", t)
            cmd(t)


# ---------------------------------------------------------------- principal
def ligar_webhook() -> bool:
    """Chamado pelo /ligar do Worker: registra o endereço dele no Telegram (o token do bot está aqui)."""
    url = os.getenv("WEBHOOK", "").strip()
    if not url:
        return False
    if not re.fullmatch(r"https://[\w.-]+\.workers\.dev/telegram", url):
        print("endereço de webhook recusado:", url); return True
    try:
        avisos.tg("setWebhook", {"url": url, "allowed_updates": ["message", "callback_query"]})
        est["webhook"], est["webhook_v"] = url, 2
        enviar("⚡ <b>Comandos rápidos ligados!</b> Agora respondo em ~1 min. Teste: /status")
    except Exception as e:
        print("setWebhook falhou:", e)
    return True


def anunciar_menu():
    if est.get("menu_anunciado") == 1 or not est.get("worker_t"):
        return
    enviar("🐭 <b>Bot de cara nova!</b>\nAgora tem menu com botões: avião, 🚤 barco e lancha (resposta na hora, Yjara + Navegam), "
           "📒 agenda de lanchas com WhatsApp e promoções.\n\nDica: é só escrever um trecho, tipo <code>Oriximiná Santarém</code>.",
           [[("🏠 Abrir o menu", "m")]], forte=True)
    est["menu_anunciado"] = 1


def registrar_worker(forcar=False):
    """Manda pro Worker da Cloudflare o token do bot e o resumo das configurações (pro menu responder na hora).
    Prova que é este repositório com o token OIDC do GitHub; o Worker guarda num cofre (KV)."""
    import hashlib
    u, t = os.getenv("ACTIONS_ID_TOKEN_REQUEST_URL"), os.getenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not (u and t and CHAT):
        return
    dados = {"bot": os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), "chat": CHAT,
             "rotas": [{k: r.get(k) for k in ("nome", "origem", "destino", "preco_alvo", "ativa", "pausada_ate", "ida_entre")} for r in cfg["rotas"]],
             "barcos": cfg.get("barcos") or [], "agenda": cfg.get("agenda") or []}
    marca = hashlib.sha256(json.dumps(dados, sort_keys=True, default=str).encode()).hexdigest()[:16]
    if not forcar and est.get("worker_marca") == marca and minutos_desde("worker_t") < 360:
        return
    try:
        jwt = requests.get(u + "&audience=quackvoo", headers={"Authorization": "bearer " + t}, timeout=20).json()["value"]
        r = requests.post(WORKER + "/registrar", json=json.loads(json.dumps(dados, default=str)), headers={"Authorization": "Bearer " + jwt}, timeout=20)
        if r.ok:
            est["worker_marca"], est["worker_t"] = marca, iso(AGORA)
        else:
            print("registrar no worker:", r.status_code, r.text[:100])
    except Exception as e:
        print("registrar no worker:", e)


def reativar_pausas():
    for i, r in enumerate(cfg["rotas"], 1):
        if r.get("pausada_ate") and str(r["pausada_ate"]) <= HOJE.isoformat():
            r.pop("pausada_ate"); salvar_rotas()
            enviar(f"▶️ A rota {i} ({r['nome']}) voltou a ser vigiada.")


def atualizar_webhook():
    """Inclui os toques nos botões (callback_query) no webhook já ligado."""
    if est.get("webhook") and est.get("webhook_v") != 2:
        try:
            avisos.tg("setWebhook", {"url": est["webhook"], "allowed_updates": ["message", "callback_query"]})
            est["webhook_v"] = 2
        except Exception as e:
            print("webhook v2:", e)


def radar_norte():
    if AV.get("radar") is False:
        return
    origens = AV.get("radar_origens") or radar.ORIGENS_PADRAO
    horas = float(AV.get("radar_horas", 4))
    if TUDO or minutos_desde("radar_t") >= horas * 60 - 10:
        est["radar_t"] = iso(AGORA)
        est["radar_rodada"] = est.get("radar_rodada", 0) + 1
        boas = radar.rodar(est, origens, iso(AGORA), est["radar_rodada"], SERP)
        print(f"radar: {len(est.get('radar', {}).get('ultimos', {}))} destinos conhecidos, {len(boas)} ofertas boas agora")
        teto = float(AV.get("radar_preco_max", 5000))  # destino caro demais não é "passagem boa" pra quem mora aqui
        boas = [x for x in boas if x["preco"] <= teto]
        if boas:
            texto, botoes = radar.texto_alerta(boas)
            enviar(texto, botoes, forte=True)  # Telegram (se ligado)
            try:  # no app: cada oferta separada, a melhor (maior queda) primeiro
                print("app:", app_quack.enviar([radar.aviso_app(boas)]))
            except Exception as e:
                print("app falhou:", e)
    # resumo de domingo, depois das 10h
    agora_br = AGORA.astimezone(BRT)
    if agora_br.weekday() == 6 and agora_br.hour >= 10 and est.get("radar_resumo") != HOJE.isoformat():
        txt = radar.texto_resumo(est)
        if txt:
            est["radar_resumo"] = HOJE.isoformat()
            enviar(txt)


def ofertas_oficiais():
    """Páginas de ofertas da GOL e da Azul: trechos saindo do Norte ou pro destino das suas rotas."""
    if AV.get("radar") is False or (not TUDO and minutos_desde("oficiais_t") < 110):
        return
    est["oficiais_t"] = iso(AGORA)
    lista, erros = ofertas.coletar()
    for e in erros: print("ofertas:", e)
    origens = AV.get("radar_origens") or radar.ORIGENS_PADRAO
    destinos = {}
    for _, r in ativas():
        destinos.setdefault(r["destino"], set()).update([r["origem"], *(r.get("conexoes") or [])])
    boas = ofertas.avaliar(est, lista, origens, destinos, iso(AGORA))
    print(f"ofertas oficiais: {len(lista)} trechos lidos, {len(boas)} pra avisar")
    if boas:
        L = ["✈️ <b>Oferta da própria companhia</b>", ""] + [f"🔥 {ofertas.linha(o, fontes.url_google)}" for o in boas[:6]]
        L += ["", "<i>Preço anunciado pela cia, com taxas. Toque no preço pra abrir a página de ofertas.</i>"]
        enviar("\n".join(L), [[(f"Ver ofertas da {boas[0]['cia']}", boas[0]["pagina"])]], forte=True, app="promo")


CIDADES_RIO = ["oriximina", "santarem", "terra-santa", "trombetas", "obidos", "juruti", "parintins", "manaus", "belem", "faro",
               "nhamunda", "monte-alegre", "alenquer", "prainha", "almeirim", "itacoatiara", "macapa", "santana", "breves",
               "curua", "itaituba", "alter-do-chao", "maues", "barreirinha", "boa-vista-do-ramos", "urucara", "porto-de-moz", "gurupa"]


def trecho_arg(args: list[str]) -> tuple[str, str, str | None]:
    """'/barco Oriximiná Terra Santa 12/12' → ('oriximina', 'terra-santa', '2026-12-12')."""
    a = list(args)
    dia = None
    if a and re.fullmatch(r"\d{1,2}/\d{1,2}(/\d{2,4})?|\d{4}-\d{2}-\d{2}", a[-1]):
        dia = data_arg(a.pop())
    txt = " ".join(a)
    partes = re.split(r"\s*(?:>|→|->|\bpara\b|\bpra\b|\bate\b|\baté\b)\s*", txt, flags=re.I)
    if len(partes) == 2 and all(partes):
        return barcos.slug(partes[0]), barcos.slug(partes[1]), dia
    tokens = [barcos.slug(t) for t in a]
    for i in range(1, len(tokens)):
        o, d = "-".join(tokens[:i]), "-".join(tokens[i:])
        if o in CIDADES_RIO and d in CIDADES_RIO:
            return o, d, dia
    if len(tokens) == 2:
        return tokens[0], tokens[1], dia
    raise ValueError("use: /barco Oriximiná Santarém [12/12]  (cidade com espaço: /barco Oriximiná para Terra Santa)")


def vigiar_barcos():
    """Trechos de barco/lancha vigiados: avisa saída nova à venda e queda de preço."""
    lista = cfg.get("barcos") or []
    if not lista or (not TUDO and minutos_desde("barcos_t") < 170):
        return
    est["barcos_t"] = iso(AGORA)
    mem = est.setdefault("barcos", {})
    pro_app = []
    for b in lista:
        if b.get("ativo") is False:
            continue
        k = f"{b['de']}>{b['para']}"
        try:
            saidas = barcos.proximos(b["de"], b["para"], int(b.get("dias", 10)))
        except barcos.ErroBarco as e:
            print("barcos:", k, e); continue
        for dia, vs in saidas.items():
            for v in vs[:6]:
                pro_app.append({"de": barcos.nome(b["de"]), "para": barcos.nome(b["para"]), "data": dia, "hora": (v.get("horario") or "")[-5:],
                                "preco": v.get("preco"), "empresa": v.get("empresa") or v.get("fonte") or "", "embarcacao": barcos.nome_barco(v.get("embarcacao") or ""),
                                "duracao": v.get("duracao") or "", "link": v.get("url") or ""})
        m = mem.setdefault(k, {"vistos": {}})
        primeira = not m.get("iniciado")
        novas, caiu = [], []
        for dia, vs in saidas.items():
            for v in vs:
                vid = str(v["id"])
                antes = m["vistos"].get(vid)
                if antes is None and not primeira:
                    novas.append((dia, v))
                elif antes and v["preco"] <= antes * 0.9:
                    caiu.append((dia, v, antes))
                m["vistos"][vid] = v["preco"]
        m["iniciado"] = True
        m["vistos"] = dict(list(m["vistos"].items())[-300:])
        if novas or caiu:
            L = [f"🚤 <b>{barcos.nome(b['de'])} → {barcos.nome(b['para'])}</b>",
                 "<i>" + " · ".join(x for x in (f"{len(novas)} saída(s) nova(s) à venda" if novas else "", f"{len(caiu)} baixou de preço" if caiu else "") if x) + "</i>", ""]
            for dia, v in novas[:6]:
                L.append(f"🆕 <b>{barcos.SEMANA[A.d(dia).weekday()]} {A.d(dia):%d/%m} {v['horario'][-5:]}</b> · <a href=\"{v['url']}\">{barcos._rs(v['preco'])}</a>")
                L.append(f"      └ {barcos.nome_barco(v['embarcacao'])}")
            for dia, v, antes in caiu[:4]:
                L.append(f"📉 <b>{barcos.SEMANA[A.d(dia).weekday()]} {A.d(dia):%d/%m} {v['horario'][-5:]}</b> · <a href=\"{v['url']}\">{barcos._rs(v['preco'])}</a> <s>{barcos._rs(antes)}</s>")
                L.append(f"      └ {barcos.nome_barco(v['embarcacao'])}")
            L += ["", "<i>Toque no preço pra comprar</i>"]
            enviar("\n".join(L), [[("🔎 Ver todas as saídas", f"b|{b['de']}|{b['para']}|0"), ("🏠 Menu", "m")]], forte=bool(caiu) or len(novas) <= 3, app="barco")


    if AV.get("app", True) is not False and app_quack.mudou(est, "app_barcos_h", pro_app):
        app_quack.enviar(barcos=pro_app[:80])


# ---------------------------------------------------------------- 5. app Quack Viagem
def aplicar_pedido(p: dict) -> str:
    """Mudança de rota pedida pelo app: adicionar, pausar, retomar ou remover (voo ou barco)."""
    acao, r = p.get("acao"), p.get("rota") or {}
    rid = str(r.get("id") or "")
    if rid.startswith("barco:"):
        de, para = rid[6:].split(">", 1)
        lista = cfg.setdefault("barcos", [])
        alvo = [b for b in lista if b["de"] == de and b["para"] == para]
        if acao == "remover": cfg["barcos"] = [b for b in lista if b not in alvo]
        for b in alvo:
            if acao == "pausar": b["ativo"] = False
            if acao == "retomar": b.pop("ativo", None)
        salvar_rotas(); return f"barco {acao}: {de}→{para}"
    if acao == "adicionar":
        if r.get("tipo") == "barco":
            cfg.setdefault("barcos", []).append({"de": barcos.slug(r.get("de", "")), "para": barcos.slug(r.get("para", "")), "dias": 10})
            salvar_rotas(); return f"barco novo: {r.get('de')}→{r.get('para')}"
        o, d = cod_aeroporto(r.get("de", "")), cod_aeroporto(r.get("para", ""))
        datas = re.findall(r"\d{1,2}/\d{1,2}(?:/\d{2,4})?", r.get("ida") or "")
        ini = data_arg(datas[0]) if datas else (HOJE + timedelta(days=7)).isoformat()
        fim = data_arg(datas[1]) if len(datas) > 1 else (A.d(ini) + timedelta(days=30)).isoformat()
        n = re.search(r"(\d+)\s*noite", r.get("volta") or "")
        nova = {"nome": f"{aeroportos.nome(o)} → {aeroportos.nome(d)}", "origem": o, "destino": d, "ida_entre": [ini, fim],
                "noites": int(n.group(1)) if n else 0, "adultos": max(1, min(9, int(r.get("adultos") or 1))), "queda_minima": 5}
        if r.get("alvo"): nova["preco_alvo"] = int(r["alvo"])
        base, k = nova["nome"], 2
        while any(x["nome"] == nova["nome"] for x in cfg["rotas"]):  # mesma rota em outra data: nome próprio, histórico próprio
            nova["nome"] = f"{base} ({A.br(ini)})" if k == 2 else f"{base} ({A.br(ini)} #{k})"; k += 1
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(r.get("dia") or "")):  # dia que a pessoa marcou no calendário do app
            nova["dia_preferido"], nova["flex"] = r["dia"], int(r.get("flex") or 0)
        elif r.get("flex") == "mes":
            nova["flex"] = "mes"
        if r.get("so_direto"): nova["so_direto"] = True
        if r.get("madrugada") is False: nova["madrugada"] = False
        cfg["rotas"].append(nova); salvar_rotas(); return "rota nova: " + nova["nome"]
    alvo = next((x for x in cfg["rotas"] if x["nome"] == rid), None)
    if not alvo:
        return "rota não achada: " + rid
    if acao == "editar":
        if "alvo" in r:
            if r.get("alvo"): alvo["preco_alvo"] = int(r["alvo"])
            else: alvo.pop("preco_alvo", None)
        datas = re.findall(r"\d{1,2}/\d{1,2}(?:/\d{2,4})?", r.get("ida") or "")
        if len(datas) >= 2: alvo["ida_entre"] = [data_arg(datas[0]), data_arg(datas[1])]
        if "volta" in r:
            n = re.search(r"(\d+)\s*noite", r.get("volta") or "")
            alvo["noites"] = int(n.group(1)) if n else 0
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(r.get("dia") or "")):
            alvo["dia_preferido"], alvo["flex"] = r["dia"], int(r.get("flex") or 0)
        elif r.get("flex") == "mes":
            alvo.pop("dia_preferido", None); alvo["flex"] = "mes"
        if "adultos" in r: alvo["adultos"] = max(1, min(9, int(r.get("adultos") or 1)))
        if "so_direto" in r: alvo["so_direto"] = bool(r.get("so_direto"))
        if "madrugada" in r: alvo["madrugada"] = r.get("madrugada") is not False
        salvar_rotas(); return f"editada: {rid}"
    if acao == "remover": cfg["rotas"].remove(alvo)
    elif acao == "pausar": alvo["ativa"] = False
    elif acao == "retomar": alvo.pop("ativa", None); alvo.pop("pausada_ate", None)
    salvar_rotas(); return f"{acao}: {rid}"


def cod_aeroporto(txt: str) -> str:
    """'MAO', 'Manaus' ou 'Trombetas' → código IATA."""
    t = txt.strip()
    if re.fullmatch(r"[A-Za-z]{3}", t) and t.upper() in aeroportos.AEROPORTOS:
        return t.upper()
    s = aeroportos.sem_acento(t)
    for cod, (nome_, extras) in aeroportos.AEROPORTOS.items():
        if s and (s == aeroportos.sem_acento(nome_) or s in extras or aeroportos.sem_acento(nome_).startswith(s)):
            return cod
    if re.fullmatch(r"[A-Za-z]{3}", t):
        return t.upper()
    raise ValueError(f"não conheço o aeroporto “{txt}”")


def pausar_vencidas():
    """Rota cuja janela de ida já passou: pausa sozinha e avisa no app (100)."""
    hoje = HOJE.isoformat()
    for r in cfg["rotas"]:
        fim = str((r.get("ida_entre") or ["", ""])[1] or "")
        if r.get("ativa") is not False and fim and fim < hoje:
            r["ativa"] = False
            salvar_rotas()
            enviar(f"⏸️ Pausei {r['nome']}: as datas de ida já passaram. Edite a rota no app se ainda quiser vigiar.", app="sistema")


def app_sincronizar():
    if AV.get("app", True) is False or not app_quack.URL:
        return
    fila = app_quack.pedidos()
    if fila: print(f"app: {len(fila)} pedido(s) na fila")
    for p in fila:
        try:
            feito = aplicar_pedido(p)
            print("app:", feito)
            rr = p.get("rota") or {}
            nome_r = f"{rr.get('de', '')} → {rr.get('para', '')}"
            if p.get("acao") == "adicionar" and not feito.startswith("rota não"):
                nome_nova = feito.split(': ', 1)[-1]
                ja = False
                if rr.get("tipo", "voo") == "voo":
                    try:  # busca só a rota nova agora, sem esperar as 10h/18h
                        github("POST", "actions/workflows/quackvoo.yml/dispatches", json={"ref": "main", "inputs": {"forcar": "false", "rota": nome_nova}})
                        ja = True
                    except Exception as e:
                        print("busca da rota nova falhou:", e)
                enviar(f"✅ Comecei a vigiar {nome_nova}." + (" O primeiro preço chega em uns 5 minutos." if ja else " O preço aparece na próxima busca."), app="sistema")
            elif p.get("acao") == "editar" and not feito.startswith("rota não"):
                enviar(f"✅ Rota {rr.get('id') or nome_r} atualizada.", app="sistema")
        except Exception as e:
            print("pedido do app falhou:", e)
            enviar(f"⚠️ Não consegui aplicar o pedido do app ({p.get('acao')} {(p.get('rota') or {}).get('de', '')}→{(p.get('rota') or {}).get('para', '')}): {e}", app="sistema")
    rotas_app = []
    for r in cfg["rotas"]:
        ida = r.get("ida_entre") or ["", ""]
        # só buscas cujo melhor dia cai no período atual da rota (rota recriada com o mesmo nome não herda preço antigo)
        ex = [e for e in (hist.get(r["nome"], {}).get("execucoes") or [])
              if not ida[0] or not e.get("dia") or str(ida[0]) <= str(e["dia"]) <= str(ida[1])]
        rec = hist.get(r["nome"], {}).get("recorde")
        if rec and ida[0] and not (str(ida[0]) <= str(rec.get("dia", "")) <= str(ida[1])): rec = None
        rotas_app.append({"id": r["nome"], "tipo": "voo", "de": aeroportos.nome(r["origem"]), "para": aeroportos.nome(r["destino"]),
                          "periodo": f"{A.br(str(ida[0]))} a {A.br(str(ida[1]))}" if ida[0] else "", "volta": bool(r.get("noites")),
                          "alvo": r.get("preco_alvo"), "ultimo": ex[-1]["melhor"] if ex else None, "ativa": r.get("ativa") is not False,
                          # histórico curto pro gráfico do app: menor preço de cada busca completa (últimas 30)
                          "hist": [{"t": e.get("t"), "p": e.get("melhor")} for e in ex[-30:] if e.get("melhor")],
                          # pro detalhe da rota no app: códigos, datas, melhor dia, recorde e o calendário da última busca
                          "origem": r["origem"], "destino": r["destino"], "noites": int(r.get("noites") or 0),
                          "ida_ini": str(ida[0]), "ida_fim": str(ida[1]), "dia": ex[-1].get("dia") if ex else None,
                          "recorde": rec, "dia_preferido": r.get("dia_preferido"), "flex": r.get("flex"),
                          "adultos": r.get("adultos", 1), "so_direto": bool(r.get("so_direto")), "madrugada": r.get("madrugada") is not False,
                          "voo": hist.get(r["nome"], {}).get("ultimo_voo"),
                          "normal": round(median([e["melhor"] for e in ex[-30:]])) if len(ex) >= 4 else None,
                          "inicio": ex[0]["melhor"] if ex else None,
                          "cal": dict(list((hist.get(r["nome"], {}).get("ultimo_cal") or {}).items())[:62])})
    for b in cfg.get("barcos") or []:
        rotas_app.append({"id": f"barco:{b['de']}>{b['para']}", "tipo": "barco", "de": barcos.nome(b["de"]), "para": barcos.nome(b["para"]),
                          "periodo": f"próximos {b.get('dias', 10)} dias", "ativa": b.get("ativo") is not False})
    if app_quack.mudou(est, "app_rotas_h", rotas_app):
        app_quack.enviar(rotas=rotas_app)


def comando_do_worker() -> bool:
    """Comando que chegou pelo Worker da Cloudflare (resposta rápida). Só obedece ao seu chat."""
    bruto = os.getenv("COMANDO", "").strip()
    if not bruto:
        return False
    try:
        d = json.loads(bruto)
    except ValueError:
        return True
    if d.get("cq"):  # toque em botão: tira o "carregando" do botão
        try: avisos.tg("answerCallbackQuery", {"callback_query_id": d["cq"], "text": "🐭 Feito!"})
        except Exception: pass
    if d.get("app") and d.get("texto") == "/app":  # app Quack Viagem mandou um pedido: aplica na hora
        print("comando (app): aplicar pedidos")
        app_sincronizar()
        return True
    if d.get("app") and d.get("texto") in ("/agora",):  # botão "Buscar agora" do app Quack Viagem
        print("comando (app):", d["texto"])
        cmd(d["texto"])
        return True
    if str(d.get("chat")) == CHAT and str(d.get("texto", "")).startswith("/"):
        print("comando (worker):", d["texto"])
        cmd(d["texto"])
    return True


def main():
    if not os.getenv("TELEGRAM_BOT_TOKEN"):
        sys.exit("Falta TELEGRAM_BOT_TOKEN.")
    if ligar_webhook() or comando_do_worker():  # rodada curta
        tarefas = []
    else:
        tarefas = [("webhook", atualizar_webhook), ("comandos", comandos), ("pausas", reativar_pausas), ("saúde", saude),
                   ("compras", vigiar_compras), ("promoções", vigiar_promos), ("checagem rápida", checagem_rapida),
                   ("radar do norte", radar_norte), ("ofertas oficiais", ofertas_oficiais), ("barcos", vigiar_barcos), ("comandos", comandos),
                   ("rotas vencidas", pausar_vencidas), ("app Quack Viagem", app_sincronizar)]
    for nome, tarefa in tarefas + [("worker", registrar_worker), ("anúncio", anunciar_menu)]:
        try:
            tarefa()
        except Exception as e:
            print(f"{nome} falhou:", e)
    VIGIA.parent.mkdir(exist_ok=True)
    VIGIA.write_text(json.dumps(est, ensure_ascii=False, indent=1, default=str))
    if mudou_rotas: print("rotas.yaml alterado por comando")


if __name__ == "__main__":
    main()
