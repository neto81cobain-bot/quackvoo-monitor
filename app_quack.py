"""
Ponte Xaropinho → app Quack Viagem (aba Xaropinho).

`enviar(...)` manda avisos, a lista de rotas e os barcos pro servidor do app;
`pedidos()` traz as mudanças de rota feitas no app (adicionar, pausar, retomar, remover).

Sem senha guardada: dentro do GitHub Actions, o monitor prova quem é com o token OIDC do GitHub
(precisa de `permissions: id-token: write` no workflow). Fora dele, dá pra usar XARO_KEY.
Desligar: `app: false` em avisos do rotas.yaml.
"""
import json
import os
import urllib.request

URL = os.getenv("QUACK_URL", "https://quack-api.quackvoo-neto.workers.dev").rstrip("/")
KEY = os.getenv("XARO_KEY", "")
_TOKEN = {"v": None}


def _oidc() -> str:
    """Token OIDC do GitHub Actions (vale ~5 min; um por rodada basta)."""
    if _TOKEN["v"] is not None:
        return _TOKEN["v"]
    url, tok = os.getenv("ACTIONS_ID_TOKEN_REQUEST_URL"), os.getenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    _TOKEN["v"] = ""
    if url and tok:
        try:
            req = urllib.request.Request(url + "&audience=quack-api", headers={"Authorization": "bearer " + tok})
            with urllib.request.urlopen(req, timeout=15) as r:
                _TOKEN["v"] = json.loads(r.read()).get("value", "")
        except Exception as e:
            print("app: sem token do GitHub:", e)
    return _TOKEN["v"]


def _req(path, data=None):
    cab = {"content-type": "application/json", "user-agent": "xaropinho"}
    if KEY:
        cab["x-xaro-key"] = KEY
    elif _oidc():
        cab["authorization"] = "Bearer " + _oidc()
    else:
        if os.getenv("GITHUB_ACTIONS"): print("quack app: sem token do GitHub (id-token) nem XARO_KEY")
        return None  # fora do GitHub Actions e sem chave: não manda
    req = urllib.request.Request(URL + path, data=json.dumps(data).encode() if data is not None else None,
                                 method="POST" if data is not None else "GET", headers=cab)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"{}")
    except Exception as e:  # o app nunca pode derrubar o monitor
        print("quack app:", e)
        return None


FEED_VERSAO = 2  # contrato do feed: o app (src/services/feed.js) lê esta versão e aceita as antigas
VEREDITOS = ("forte", "bom", "normal", "caro")


def veredito(preco, normal, alvo=None):
    """forte: >=25% abaixo do normal ou dentro do alvo · bom: >=10% · normal · caro: acima do normal. Mesma regra do app."""
    if not preco or preco <= 0:
        return None
    if alvo and preco <= alvo:
        return "forte"
    if not normal or normal <= 0:
        return None
    d = round((1 - preco / normal) * 100)
    if d >= 25: return "forte"
    if d >= 10: return "bom"
    return "caro" if preco > normal * 1.05 else "normal"


def proxima_busca(agora=None, horas=("10:07", "18:07")):
    """Próxima busca automática (horário de Brasília, UTC-3), em ISO UTC."""
    from datetime import datetime, timedelta, timezone
    agora = agora or datetime.now(timezone.utc)
    br = agora - timedelta(hours=3)
    for dia in (0, 1):
        for h in horas:
            hh, mm = map(int, h.split(":"))
            c = (br + timedelta(days=dia)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if c > br:
                return (c + timedelta(hours=3)).replace(tzinfo=timezone.utc).isoformat(timespec="seconds")


ERRO_CURTO = "o Google Voos não respondeu"


def validar_feed(corpo: dict) -> list:
    """Confere o que vai para o app. Devolve a lista de problemas (vazia = ok). Usado nos testes e antes de enviar."""
    erros = []
    st = corpo.get("status")
    if st is not None:
        if st.get("versao") != FEED_VERSAO: erros.append("status.versao")
        if st.get("ok") is False and not st.get("erro_curto"): erros.append("status.erro_curto")
        if not st.get("pausado") and not st.get("proxima_em"): erros.append("status.proxima_em")
    for i, r in enumerate(corpo.get("rotas") or []):
        if not r.get("id"): erros.append(f"rotas[{i}].id")
        if r.get("veredito") not in (None, *VEREDITOS): erros.append(f"rotas[{i}].veredito")
        for h in r.get("hist") or []:
            if h.get("p") is None and not h.get("falhou"): erros.append(f"rotas[{i}].hist sem preço e sem falhou")
    for i, a in enumerate(corpo.get("avisos") or []):
        if a.get("veredito") not in (None, *VEREDITOS): erros.append(f"avisos[{i}].veredito")
        if a.get("tipo") in ("voo", "barco") and a.get("rota") and not a.get("rotaId"): erros.append(f"avisos[{i}].rotaId")
    return erros


def aviso(titulo, texto="", *, tipo="voo", preco=None, antes=None, de="", para="", data="", volta="", hora="",
          empresa="", link="", id=None, **extra):
    """Monta um aviso no formato que o app entende. tipo: voo | barco | promo | sistema.
    extra (opcional, o app usa quando tem): rota, motivo, selos[], normal, desconto, conselho, paradas,
    chegada, ofertas[{de, para, preco, normal, dia, cia, direto, link}]."""
    if preco and extra.get("normal") and "veredito" not in extra:
        extra["veredito"] = veredito(preco, extra["normal"])
    if extra.get("rota") and "rotaId" not in extra:
        extra["rotaId"] = extra["rota"]  # o app abre direto na rota quando a pessoa toca no aviso
    a = {"tipo": tipo, "titulo": titulo, "texto": texto, "preco": preco, "antes": antes, "de": de, "para": para,
         "data": data, "volta": volta, "hora": hora, "empresa": empresa, "link": link, **extra}
    if id:
        a["id"] = id  # mesmo id = não repete o aviso
    return {k: v for k, v in a.items() if v not in (None, "")}


def enviar(avisos=(), rotas=None, barcos=None, status=None):
    """avisos: lista de aviso(...). rotas: [{id, tipo, de, para, periodo, volta, alvo, ultimo, ativa}].
    barcos: [{de, para, data, hora, preco, empresa, embarcacao, duracao, link}]."""
    corpo = {"avisos": list(avisos)}
    if rotas is not None:
        corpo["rotas"] = rotas
    if barcos is not None:
        corpo["barcos"] = barcos
    if status is not None:
        corpo["status"] = {"versao": FEED_VERSAO, **status}  # {"busca_at", "proxima_em", "ok", "erro_curto", "pausado"}
    for problema in validar_feed(corpo):
        print("feed fora do contrato:", problema)
    if not corpo["avisos"] and rotas is None and barcos is None and status is None:
        return None
    return _req("/v1/xaro/push", corpo)


def pedidos():
    """Mudanças pedidas pelo app desde a última busca: [{acao, rota, at}]. Some da fila ao ler."""
    r = _req("/v1/xaro/pedidos")
    return (r or {}).get("pedidos", [])


# ---------------------------------------------------------------- conversões
def html_para_aviso(texto_html: str, botoes=None, tipo: str = "voo", id: str | None = None) -> dict:
    """Mensagem do Telegram (HTML) → aviso do app: 1ª linha vira título, o resto (sem os blocos recolhidos) vira texto."""
    import hashlib
    import html as H
    import re
    sem_bloco = re.sub(r"<blockquote[^>]*>.*?</blockquote>", "", texto_html or "", flags=re.S)
    links = re.findall(r'href="(https?://[^"]+)"', texto_html or "")
    plano = H.unescape(re.sub(r"<[^>]+>", "", sem_bloco))
    linhas = [l.strip() for l in plano.splitlines() if l.strip()]
    titulo = linhas[0] if linhas else "🐭 Xaropinho"
    corpo = " · ".join(linhas[1:6])[:300]
    link = ""
    for linha in botoes or []:
        for _, u in linha:
            if str(u).startswith(("http://", "https://")) and not link:
                link = u
    link = link or (links[0] if links else "")
    m = re.search(r"R\$\s*([\d.]+(?:,\d{2})?)", plano)
    preco = float(m.group(1).replace(".", "").replace(",", ".")) if m else None
    chave = id or hashlib.sha1((titulo + corpo).encode()).hexdigest()[:16]
    return aviso(titulo[:120], corpo, tipo=tipo, preco=preco, link=link, id=chave)


def mudou(est: dict, chave: str, valor) -> bool:
    """Evita gravar no servidor o que não mudou (o plano grátis da Cloudflare tem 1.000 gravações/dia)."""
    import hashlib
    h = hashlib.sha1(json.dumps(valor, sort_keys=True, default=str).encode()).hexdigest()
    if est.get(chave) == h:
        return False
    est[chave] = h
    return True
