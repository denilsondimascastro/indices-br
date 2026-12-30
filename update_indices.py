#!/usr/bin/env python3
"""Gera data/extras.json: dados públicos complementares para o Painel de Compras.

Roda no GitHub Actions depois do update_indices.py. Só usa a biblioteca padrão do Python.
Cada bloco é independente: se uma fonte falhar, o bloco anterior (do arquivo já gravado) é mantido
e a execução NÃO quebra. Só entra dado público: nada de fornecedor, pedido ou contrato.

Blocos:
  feriados     BrasilAPI (nacionais) + feriado estadual do Pará + data/feriados_locais.json (opcional)
  reajuste     BCB SGS: INCC-M (192), IGP-DI (190), IPC-Fipe (193), CDI do mês (4391),
               Selic meta (432), salário mínimo (1619)
  focus        BCB Olinda, Expectativas de mercado (mediana): IPCA, Câmbio, Selic
  anp          ANP, preços médios semanais (resumo semanal .xlsx): diesel e demais, Brasil e Pará
  commodities  Yahoo Finance (cotações de bolsa, opcional): cobre, alumínio, diesel NY, WTI, soja, milho
"""
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

OUT_DIR = os.environ.get("OUT_DIR", "data")
UA = {"User-Agent": "painel-compras-extras/1.0"}
HOJE = dt.date.today()


# ---------------------------------------------------------------- utilidades
def get_bytes(url, timeout=40, tentativas=3):
    ultimo = None
    for i in range(tentativas):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            ultimo = e
            print("  tentativa %d/%d falhou (%s): %s" % (i + 1, tentativas, e, url[:100]), file=sys.stderr)
            time.sleep(3 * (i + 1))
    raise ultimo


def get_json(url, **k):
    return json.loads(get_bytes(url, **k).decode("utf-8"))


def tentar(nome, fn):
    try:
        r = fn()
        if r:
            print("ok: %s" % nome)
        return r
    except Exception as e:
        print("aviso: %s indisponível (%s)" % (nome, e), file=sys.stderr)
        return None


def br(d):          # 2026-12-04 -> 04/12/2026
    return "{2}/{1}/{0}".format(*d.split("-"))


def iso(d):         # 04/12/2026 -> 2026-12-04
    return "{2}-{1}-{0}".format(*d.split("/"))


def sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", str(s)) if unicodedata.category(c) != "Mn").upper().strip()


# ---------------------------------------------------------------- 1. feriados
FERIADOS_ESTADUAIS_PA = [("08-15", "Adesão do Pará à Independência (estadual)")]


def feriados():
    anos = [HOJE.year, HOJE.year + 1, HOJE.year + 2]
    out = {}
    for ano in anos:
        lista = {}
        try:
            for x in get_json("https://brasilapi.com.br/api/feriados/v1/%d" % ano):
                lista[x["date"]] = x["name"]
        except Exception as e:
            print("aviso: feriados %d (%s)" % (ano, e), file=sys.stderr)
            continue
        for md, nome in FERIADOS_ESTADUAIS_PA:
            lista.setdefault("%d-%s" % (ano, md), nome)
        out[str(ano)] = lista
    try:                                     # feriados municipais que o usuário mantém no repositório
        extra = json.load(open(os.path.join(OUT_DIR, "feriados_locais.json"), encoding="utf-8"))
        for x in extra:
            out.setdefault(x["data"][:4], {})[x["data"]] = "%s (%s)" % (x["nome"], x.get("local", "local"))
    except (OSError, ValueError, KeyError):
        pass
    if not out:
        return None
    return {a: [[br(d), n] for d, n in sorted(m.items())] for a, m in sorted(out.items())}


# ---------------------------------------------------------------- 2. reajustes (SGS)
def sgs(code, ini):
    url = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.%s/dados?formato=json&dataInicial=%s" % (code, br(ini))
    for i in range(4):
        try:
            return [(iso(x["data"]), float(x["valor"])) for x in json.loads(get_bytes(url, 45, 1).decode("utf-8"))]
        except Exception as e:
            print("  SGS %s tentativa %d/4: %s" % (code, i + 1, e), file=sys.stderr)
            time.sleep(4 * (i + 1))
    raise RuntimeError("SGS %s indisponível" % code)


def mensal(code, meses=30):
    ini = (HOJE.replace(day=1) - dt.timedelta(days=31 * meses)).isoformat()
    m = {d[:7]: v for d, v in sgs(code, ini)}
    ks = sorted(m)[-24:]
    p = 1.0
    for k in ks[-12:]:
        p *= 1 + m[k] / 100
    return {"ym": ks[-1], "m": m[ks[-1]], "a12": round((p - 1) * 100, 2) if len(ks) >= 12 else None,
            "serie": {k: m[k] for k in ks}}


def nivel(code, ini):
    """Série em degraus (Selic meta, salário mínimo): último valor e histórico de mudanças."""
    rows = sgs(code, ini)
    mud = []
    for d, v in rows:
        if not mud or mud[-1][1] != v:
            mud.append((d, v))
    return {"d": br(rows[-1][0]), "v": rows[-1][1], "mudancas": [[br(d), v] for d, v in mud[-8:]]}


def reajuste():
    out = {}
    for chave, cod in (("incc", 192), ("igpdi", 190), ("ipcfipe", 193), ("cdi", 4391)):
        r = tentar("SGS " + chave, lambda c=cod: mensal(c))
        if r:
            out[chave] = r
    ini = (HOJE - dt.timedelta(days=900)).isoformat()
    for chave, cod in (("selic", 432), ("salmin", 1619)):
        r = tentar("SGS " + chave, lambda c=cod: nivel(c, ini))
        if r:
            out[chave] = r
    return out or None


# ---------------------------------------------------------------- 3. Focus (Olinda)
def focus():
    base = "https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/ExpectativasMercadoAnuais"
    out = {}
    for ind in ("IPCA", "Câmbio", "Selic"):
        for ano in (HOJE.year, HOJE.year + 1, HOJE.year + 2):
            q = urllib.parse.urlencode({
                "$top": "40", "$format": "json", "$orderby": "Data desc",
                "$filter": "Indicador eq '%s' and DataReferencia eq '%d' and baseCalculo eq 0" % (ind, ano),
            }, quote_via=urllib.parse.quote)
            try:
                rows = get_json(base + "?" + q, timeout=40, tentativas=2).get("value", [])
            except Exception as e:
                print("aviso: Focus %s %d (%s)" % (ind, ano, e), file=sys.stderr)
                continue
            if not rows:
                continue
            ult = rows[0]
            d0 = dt.date.fromisoformat(ult["Data"][:10])
            ant = next((r for r in rows if dt.date.fromisoformat(r["Data"][:10]) <= d0 - dt.timedelta(days=28)), None)
            out.setdefault(ind, {})[str(ano)] = {
                "d": br(ult["Data"][:10]), "mediana": ult["Mediana"],
                "mediana_4s": ant["Mediana"] if ant else None,
            }
    return out or None


# ---------------------------------------------------------------- 4. ANP (xlsx sem biblioteca externa)
ANP_PAGINA = ("https://www.gov.br/anp/pt-br/assuntos/precos-e-defesa-da-concorrencia/precos/"
              "levantamento-de-precos-de-combustiveis-ultimas-semanas-pesquisadas")


def anp_link_mais_novo():
    html = get_bytes(ANP_PAGINA, timeout=60).decode("utf-8", "replace")
    achados = []
    for h in re.findall(r'href="([^"]*resumo_semanal_lpc[^"]*\.xlsx)"', html, flags=re.I):
        nums = re.findall(r"(20\d\d)[-_](\d{1,2})[-_](\d{1,2})", h)
        if len(nums) >= 2:
            a, m, d = nums[-1]                   # data final da semana
            achados.append(((int(a), int(m), int(d)), h))
    if not achados:
        raise RuntimeError("nenhum arquivo semanal encontrado na página da ANP")
    achados.sort()
    url = achados[-1][1]
    return urllib.parse.urljoin(ANP_PAGINA, url)


def xlsx_linhas(dados, preferir=("ESTADOS",)):
    """Lê a planilha mais adequada do .xlsx: devolve lista de linhas (listas de valores)."""
    z = zipfile.ZipFile(io.BytesIO(dados))
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    comp = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
            comp.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    alvo = {r.get("Id"): r.get("Target") for r in rels}
    folhas = []
    for s in wb.find("m:sheets", ns):
        rid = s.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        t = alvo[rid].lstrip("/")
        folhas.append((s.get("name"), t if t.startswith("xl/") else "xl/" + t))
    escolhida = next((f for f in folhas for p in preferir if p in sem_acento(f[0])), folhas[0])
    linhas = []
    for row in ET.fromstring(z.read(escolhida[1])).iter("{%s}row" % ns["m"]):
        r = {}
        for c in row.findall("m:c", ns):
            col = re.match(r"[A-Z]+", c.get("r")).group(0)
            v = c.find("m:v", ns)
            if v is None:
                t = c.find("m:is", ns)
                val = "".join(x.text or "" for x in t.iter("{%s}t" % ns["m"])) if t is not None else None
            elif c.get("t") == "s":
                val = comp[int(v.text)]
            else:
                val = v.text
            r[col] = val
        if r:
            linhas.append(r)
    return escolhida[0], linhas


def num(x):
    try:
        return float(str(x).replace(",", "."))
    except (TypeError, ValueError):
        return None


def serial_data(x):
    try:
        return (dt.date(1899, 12, 30) + dt.timedelta(days=int(float(x)))).isoformat()
    except (TypeError, ValueError):
        return None


def anp_aba(dados, preferir):
    nome, linhas = xlsx_linhas(dados, preferir)
    cab = None
    for i, r in enumerate(linhas):
        txt = {c: sem_acento(v) for c, v in r.items() if v}
        if any("PRODUTO" in v for v in txt.values()) and any("PRECO MEDIO REVENDA" in v for v in txt.values()):
            cab = (i, txt)
            break
    if not cab:
        raise RuntimeError("cabeçalho não encontrado na planilha '%s'" % nome)
    i0, txt = cab
    col = lambda *pal: next(c for c, v in txt.items() if all(p in v for p in pal))
    c_prod, c_preco = col("PRODUTO"), col("PRECO MEDIO REVENDA")
    c_ini = next((c for c, v in txt.items() if "DATA INICIAL" in v), None)
    c_fim = next((c for c, v in txt.items() if "DATA FINAL" in v), None)
    c_uf = next((c for c, v in txt.items() if v in ("ESTADO", "ESTADOS", "UF") or v.startswith("ESTADO")), None)
    c_un = next((c for c, v in txt.items() if "UNIDADE" in v), None)
    res = {"brasil": {}, "para": {}}
    semana = None
    for r in linhas[i0 + 1:]:
        prod, preco = r.get(c_prod), num(r.get(c_preco))
        if not prod or preco is None:
            continue
        uf = sem_acento(r.get(c_uf, "")) if c_uf else ""
        alvo = "para" if uf in ("PARA", "PA") else ("brasil" if uf in ("", "BRASIL") else None)
        if not alvo:
            continue
        res[alvo][prod.strip()] = {"v": round(preco, 3), "un": (r.get(c_un) or "").strip()}
        if c_ini and c_fim and r.get(c_ini):
            semana = [serial_data(r[c_ini]), serial_data(r.get(c_fim))]
    if semana and all(semana):
        res["semana"] = [br(semana[0]), br(semana[1])]
    return res


def anp_extrair(dados):
    """Pará vem da aba ESTADOS; o preço do Brasil, da aba BRASIL."""
    est = anp_aba(dados, ("ESTADOS",))
    try:
        bra = anp_aba(dados, ("BRASIL",))
    except Exception as e:
        print("aviso: aba BRASIL da ANP (%s)" % e, file=sys.stderr)
        bra = {"brasil": {}}
    res = {"para": est["para"], "brasil": bra["brasil"] or est["brasil"]}
    if est.get("semana") or bra.get("semana"):
        res["semana"] = est.get("semana") or bra.get("semana")
    if not res["para"] and not res["brasil"]:
        raise RuntimeError("sem linhas de Pará/Brasil")
    return res


def anp(antigo=None):
    url = anp_link_mais_novo()
    print("  ANP:", url)
    novo = anp_extrair(get_bytes(url, timeout=90))
    novo["fonte"] = url
    hist = list((antigo or {}).get("hist_diesel") or (antigo or {}).get("hist") or [])
    sem = novo.get("semana", [None])[0]
    dies = novo["para"] or {}
    pa_dies = next((v for k, v in dies.items() if "DIESEL" in k.upper() and "S10" in k.upper()),
                   next((v for k, v in dies.items() if "DIESEL" in k.upper()), None))
    br_dies = next((v for k, v in novo["brasil"].items() if "DIESEL" in k.upper() and "S10" in k.upper()),
                   next((v for k, v in novo["brasil"].items() if "DIESEL" in k.upper()), None))
    if sem and (pa_dies or br_dies) and not any(h[0] == sem for h in hist):
        hist.append([sem, pa_dies["v"] if pa_dies else None, br_dies["v"] if br_dies else None])
    novo["hist_diesel"] = sorted(hist, key=lambda h: iso(h[0]))[-26:]   # [semana, PA, Brasil]; ~6 meses
    novo.pop("hist", None)
    return novo


# ---------------------------------------------------------------- 5. commodities (Yahoo)
COMMODITIES = [
    ("HG=F", "Cobre", "US$/lb"), ("ALI=F", "Alumínio", "US$/t"), ("HO=F", "Diesel NY (ULSD)", "US$/gal"),
    ("CL=F", "Petróleo WTI", "US$/bbl"), ("ZS=F", "Soja", "US¢/bu"), ("ZC=F", "Milho", "US¢/bu"),
]


def yahoo(sym):
    j = get_json("https://query1.finance.yahoo.com/v8/finance/chart/%s?interval=1d&range=3mo" % urllib.parse.quote(sym),
                 timeout=30, tentativas=2)
    r = j["chart"]["result"][0]
    ts, cl = r["timestamp"], r["indicators"]["quote"][0]["close"]
    pts = [(dt.datetime.fromtimestamp(t, dt.timezone.utc).date().isoformat(), c) for t, c in zip(ts, cl) if c]
    if len(pts) < 5:
        raise RuntimeError("poucos pontos")
    u, pen = pts[-1], pts[-2]
    mes_ant = next((c for d, c in reversed(pts) if d <= (dt.date.fromisoformat(u[0]) - dt.timedelta(days=30)).isoformat()), None)
    return {"d": br(u[0]), "v": round(u[1], 4), "var_dia": round((u[1] / pen[1] - 1) * 100, 2),
            "var_30d": round((u[1] / mes_ant - 1) * 100, 2) if mes_ant else None}


def commodities():
    out = {}
    for sym, nome, un in COMMODITIES:
        r = tentar("Yahoo " + sym, lambda s=sym: yahoo(s))
        if r:
            r.update({"nome": nome, "un": un, "simbolo": sym})
            out[sym] = r
    return out or None


# ---------------------------------------------------------------- principal
def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "extras.json")
    try:
        antigo = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        antigo = {}
    novo = {"versao": 1}
    blocos = (("feriados", feriados), ("reajuste", reajuste), ("focus", focus),
              ("anp", lambda: anp(antigo.get("anp"))), ("commodities", commodities))
    for nome, fn in blocos:
        r = tentar(nome, fn)
        if r:
            novo[nome] = r
        elif nome in antigo:                  # fonte fora do ar: mantém o último valor bom
            novo[nome] = antigo[nome]
            print("  mantido o bloco anterior de '%s'" % nome, file=sys.stderr)
    if len(novo) == 1:
        raise SystemExit("nenhum bloco disponível: nada gravado")
    cmp = lambda o: {k: v for k, v in o.items() if k != "atualizado"}
    if antigo and cmp(antigo) == cmp(novo):
        print("sem mudanças")
        return
    novo["atualizado"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(novo, f, ensure_ascii=False, separators=(",", ":"))
    print("extras gravado:", novo["atualizado"], "· blocos", [k for k in novo if k not in ("versao", "atualizado")],
          "· %d bytes" % os.path.getsize(path))


if __name__ == "__main__":
    main()
