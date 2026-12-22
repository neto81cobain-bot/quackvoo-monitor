"""Contrato do feed v2 entre o bot e o app Quack Viagens. Rodar: python testar_feed.py"""
from datetime import datetime, timezone
import app_quack as A


def t(nome, cond):
    print(("ok   " if cond else "FALHOU ") + nome)
    return cond


r = []
r.append(t("veredito forte/bom/normal/caro", [A.veredito(700, 1000), A.veredito(850, 1000), A.veredito(980, 1000), A.veredito(1200, 1000)] == ["forte", "bom", "normal", "caro"]))
r.append(t("dentro do alvo é forte", A.veredito(900, 1000, 950) == "forte"))
r.append(t("sem preço normal não inventa veredito", A.veredito(900, None) is None))
# 12:00 UTC = 09:00 em Brasília → próxima é 10:07 de hoje = 13:07 UTC
r.append(t("próxima busca antes das 10h", A.proxima_busca(datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)) == "2027-01-10T13:07:00+00:00"))
# 22:00 UTC = 19:00 em Brasília → próxima é 10:07 de amanhã
r.append(t("próxima busca passa para amanhã", A.proxima_busca(datetime(2027, 1, 10, 22, 0, tzinfo=timezone.utc)) == "2027-01-11T13:07:00+00:00"))
av = A.aviso("A → B", "x", preco=700, normal=1000, rota="A→B")
r.append(t("aviso traz veredito e rotaId", av.get("veredito") == "forte" and av.get("rotaId") == "A→B"))
ok = {"avisos": [av], "rotas": [{"id": "A→B", "veredito": "bom", "hist": [{"t": "2027-01-01", "p": 900}, {"t": "2027-01-02", "p": None, "falhou": True}]}],
      "status": {"versao": 2, "ok": True, "proxima_em": "2027-01-11T13:07:00+00:00"}}
r.append(t("feed certo passa", A.validar_feed(ok) == []))
r.append(t("falha sem erro_curto é apontada", "status.erro_curto" in A.validar_feed({"status": {"versao": 2, "ok": False, "proxima_em": "x"}})))
r.append(t("versão errada é apontada", "status.versao" in A.validar_feed({"status": {"versao": 1, "ok": True, "proxima_em": "x"}})))
r.append(t("histórico sem preço e sem falhou é apontado", any("hist" in e for e in A.validar_feed({"rotas": [{"id": "a", "hist": [{"t": "1", "p": None}]}]}))))
r.append(t("veredito inválido é apontado", any("veredito" in e for e in A.validar_feed({"avisos": [{"veredito": "ótimo"}]}))))
r.append(t("texto de erro sem termo técnico", not any(w in A.ERRO_CURTO.lower() for w in ("api", "servidor", "http", "serp"))))
raise SystemExit(0 if all(r) else 1)
