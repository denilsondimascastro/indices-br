#!/usr/bin/env python3
"""Atualiza data/indices.json com PTAX (todas as moedas), Brent, IPCA, INPC e IGP-M.

Só usa a biblioteca padrão do Python. Feito para rodar no GitHub Actions
(veja .github/workflows/indices.yml), mas roda em qualquer máquina com internet.

Fontes (todas abertas, sem chave):
  PTAX venda USD (fechamento)  Banco Central, SGS 1
  PTAX venda USD, EUR, CHF, GBP, JPY (fechamento, série diária)
                               Banco Central, Olinda (CotacaoMoedaPeriodoFechamento) -> campo ptaxH
  PTAX intradia (boletins)     Banco Central, Olinda (CotacaoDolarPeriodo)
  Brent spot                   EIA via FRED, série DCOILBRENTEU
  Brent futuro (1º venc.)      Yahoo Finance, símbolo BZ=F (opcional, pode falhar)
  IPCA, INPC, IGP-M            Banco Central, SGS 433, 188 e 189

O arquivo gerado tem o mesmo formato que o Painel de Compras lê (dados/indices.json).
O campo novo "ptaxH" traz {"USD":[["dd/mm/aaaa",valor],...],"EUR":[...],...}: só dias úteis
com PTAX de fechamento, desde PTAX_INI (padrão 2025-01-01). O painel usa a última cotação
anterior à data de cada pedido.
"""
import csv
import datetime as dt
import io
import json
import os
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

OUT_DIR = os.environ.get("OUT_DIR", "data")
INI = os.environ.get("INI", "2024-08-01")          # início das séries
PTAX_INI = os.environ.get("PTAX_INI", "2025-01-01")  # início da série diária de PTAX por moeda
MOEDAS = ["USD", "EUR", "CHF", "GBP", "JPY"]
UA = {"User-Agent": "painel-compras-indices/1.2"}


def get(url, timeout=60, tentativas=4):
    """GET com espera maior e novas tentativas (o servidor do Banco Central às vezes demora)."""
    ultimo = None
    for i in range(tentativas):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=max(timeout, 60)) as r:
                return r.read().decode("utf-8")
        except Exception as e:                # timeout, erro 5xx, conexão cortada
            ultimo = e
            print("tentativa %d/%d falhou (%s): %s" % (i + 1, tentativas, e, url[:90]), file=sys.stderr)
            time.sleep(3 * (i + 1))
    raise ultimo


def br(d):          # 2026-12-04 -> 04/12/2026
    return "{2}/{1}/{0}".format(*d.split("-"))


def iso(d):         # 04/12/2026 -> 2026-12-04
    return "{2}-{1}-{0}".format(*d.split("/"))


def sgs(code, ini):
    """Série do SGS. Repete se a resposta vier vazia ou quebrada (o BC às vezes devolve página de erro)."""
    d0 = br(ini)
    url = ("https://api.bcb.gov.br/dados/serie/bcdata.sgs.%s/dados?formato=json&dataInicial=%s" % (code, d0))
    dados_ = None
    for i in range(5):
        try:
            dados_ = json.loads(get(url, 60, 2))
            break
        except Exception as e:
            print("SGS %s: resposta inválida (%s), tentativa %d/5" % (code, e, i + 1), file=sys.stderr)
            time.sleep(5 * (i + 1))
    if dados_ is None:
        raise RuntimeError("SGS %s indisponível" % code)
    out = []
    for x in dados_:
        try:
            out.append((iso(x["data"]), float(x["valor"])))
        except (KeyError, ValueError):
            pass
    return out


def ptax_moeda(moeda, ini, fim=None, tentativas=4):
    """PTAX de venda (fechamento) dia a dia de uma moeda, pelo Olinda do Banco Central.

    Devolve [(aaaa-mm-dd, valor), ...] ordenado. Só entram boletins de fechamento
    (a PTAX do dia é a média dos quatro boletins, divulgada no Fechamento PTAX)."""
    fim = fim or dt.date.today().isoformat()
    f = lambda d: "{1}-{2}-{0}".format(*d.split("-"))   # aaaa-mm-dd -> mm-dd-aaaa
    q = urllib.parse.urlencode({
        "@codigoMoeda": "'%s'" % moeda,
        "@dataInicialCotacao": "'%s'" % f(ini),
        "@dataFinalCotacao": "'%s'" % f(fim),
        "$format": "json", "$top": "20000",
    }, quote_via=urllib.parse.quote, safe="@'$")
    url = ("https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
           "CotacaoMoedaPeriodoFechamento(codigoMoeda=@codigoMoeda,dataInicialCotacao=@dataInicialCotacao,"
           "dataFinalCotacao=@dataFinalCotacao)?" + q)
    out = {}
    for x in json.loads(get(url, 60, tentativas)).get("value", []):
        try:
            if "fechamento" not in str(x.get("tipoBoletim", "")).lower():
                continue
            v = float(x["cotacaoVenda"])
            if v > 0:
                out[x["dataHoraCotacao"][:10]] = v
        except (KeyError, ValueError, TypeError):
            pass
    return sorted(out.items())


def fred_brent(ini):
    txt = get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=DCOILBRENTEU&cosd=" + ini)
    out = []
    for row in list(csv.reader(io.StringIO(txt)))[1:]:
        if len(row) >= 2:
            try:
                out.append((row[0], float(row[1])))      # "." (feriado) não converte e é ignorado
            except ValueError:
                pass
    return out


def monthly_avg(rows):
    g = {}
    for d, v in rows:
        g.setdefault(d[:7], []).append(v)
    return {k: round(sum(v) / len(v), 4) for k, v in sorted(g.items())}


def a12(m):
    ks = sorted(m)[-12:]
    p = 1.0
    for k in ks:
        p *= 1 + m[k] / 100
    return round((p - 1) * 100, 2)


def monthly_index(code):
    rows = sgs(code, "2024-07-01")
    m = {d[:7]: v for d, v in rows}
    last = sorted(m)[-1]
    return m, {"ym": last, "m": m[last], "a12": a12(m)}


def ptax_hoje():
    """Último boletim PTAX do dia (abertura/intermediário/fechamento). Opcional."""
    hoje = dt.date.today()
    s = hoje.strftime("%m-%d-%Y")
    url = ("https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
           "CotacaoDolarPeriodo(dataInicial=@i,dataFinalCotacao=@f)?@i='%s'&@f='%s'&$format=json" % (s, s))
    v = json.loads(get(url)).get("value", [])
    if not v:
        return None
    u = sorted(v, key=lambda x: x["dataHoraCotacao"])[-1]
    hora = u["dataHoraCotacao"][11:13] + "h"
    return {"d": hoje.strftime("%d/%m/%Y"), "h": hora, "b": u.get("tipoBoletim", "Boletim"), "v": float(u["cotacaoVenda"])}


def brent_ice():
    """Brent futuro (1º vencimento) no Yahoo Finance. Opcional: não é API oficial."""
    j = json.loads(get("https://query1.finance.yahoo.com/v8/finance/chart/BZ=F?interval=1d&range=5d"))
    r = j["chart"]["result"][0]
    px = r["meta"]["regularMarketPrice"]
    ts = r["meta"]["regularMarketTime"]
    d = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%d/%m/%Y")
    return {"d": d, "v": round(float(px), 2), "contrato": "1º venc.", "fonte": "Yahoo Finance (BZ=F)"}


def tentar(nome, fn):
    try:
        return fn()
    except Exception as e:                    # fonte opcional fora do ar não derruba a rotina
        print("aviso: %s indisponível (%s)" % (nome, e), file=sys.stderr)
        return None


def var(rows):
    return round((rows[-1][1] / rows[-2][1] - 1) * 100, 2) if len(rows) > 1 else None


def ptax_csv_dia(d):
    """Fechamento PTAX de um dia (aaaa-mm-dd) pelo arquivo oficial do Banco Central.
    Devolve {moeda: venda} ou None se não houve cotação (feriado) ou o arquivo não abriu."""
    url = "https://www4.bcb.gov.br/Download/fechamento/%s.csv" % d.replace("-", "")
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=40) as r:
                txt = r.read().decode("latin-1")
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None                    # sem boletim nesse dia
            time.sleep(2 * (i + 1))
        except Exception:
            time.sleep(2 * (i + 1))
    else:
        return None
    out = {}
    for ln in txt.splitlines():
        c = ln.strip().split(";")
        if len(c) >= 6 and c[3].strip() in MOEDAS:
            try:
                v = float(c[5].replace(",", "."))
                if v > 0:
                    out[c[3].strip()] = v
            except ValueError:
                pass
    return out or None


def ptax_csv(ini, ant):
    """Plano B: baixa o arquivo de fechamento de cada dia útil (só os dias que faltam)."""
    ult = [ant[m][-1][0] for m in MOEDAS if ant.get(m)]
    ini_d = dt.date.fromisoformat(ini)
    if len(ult) == len(MOEDAS):                # já há histórico: refaz só os últimos dias
        ini_d = max(ini_d, dt.date.fromisoformat(iso(min(ult, key=iso))) - dt.timedelta(days=7))
    hoje = dt.date.today()
    dias = [ini_d + dt.timedelta(days=i) for i in range((hoje - ini_d).days + 1)]
    dias = [d.isoformat() for d in dias if d.weekday() < 5]
    print("PTAX por arquivo diário do BC: %d dias a consultar" % len(dias), file=sys.stderr)
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(ptax_csv_dia, dias))
    h = {m: {} for m in MOEDAS}
    for m in MOEDAS:                           # parte do que já existia
        for d, v in ant.get(m, []):
            h[m][iso(d)] = v
    for d, r in zip(dias, res):
        for m, v in (r or {}).items():
            h[m][d] = v
    return {m: [[br(d), h[m][d]] for d in sorted(h[m])] for m in MOEDAS if h[m]}


def ptax_historico(antigo, pt):
    """PTAX diária de cada moeda. Tenta o Olinda; se ele falhar (erro 500), usa o arquivo diário
    de fechamento do BC; se uma moeda continuar sem dados, mantém o que já estava no arquivo."""
    ant = (antigo or {}).get("ptaxH") or {}
    h = {}
    olinda_ok = True
    for m in MOEDAS:
        rows = None
        if olinda_ok:
            rows = tentar("PTAX " + m + " (Olinda)", lambda m=m: ptax_moeda(m, PTAX_INI, None, 1))
            if not rows:
                olinda_ok = False              # Olinda fora do ar: não insiste nas outras moedas
        if rows:
            h[m] = [[br(d), v] for d, v in rows]
    if len(h) < len(MOEDAS):
        csv_h = tentar("PTAX (arquivo diário do BC)", lambda: ptax_csv(PTAX_INI, ant)) or {}
        for m in MOEDAS:
            if m not in h and csv_h.get(m):
                h[m] = csv_h[m]
    for m in MOEDAS:
        if m not in h:
            if m in ant:
                h[m] = ant[m]
            elif m == "USD":
                h[m] = [[br(d), v] for d, v in pt if d >= PTAX_INI]
    return h


def build(antigo=None):
    pt = tentar("PTAX (SGS 1)", lambda: sgs(1, INI))
    hist = ptax_historico(antigo, pt)
    if not pt and hist.get("USD"):             # SGS fora do ar: usa o dólar do histórico diário
        pt = [(iso(d), v) for d, v in hist["USD"] if iso(d) >= INI]
    if not pt:
        raise SystemExit("PTAX vazia: abortando sem alterar o arquivo")
    br_ = tentar("Brent spot (FRED)", lambda: fred_brent(INI))
    if not br_:
        print("aviso: Brent spot indisponível, mantendo o valor anterior do arquivo", file=sys.stderr)
    idx = {}
    for nome, cod in (("ipca", 433), ("inpc", 188), ("igpm", 189)):
        r = tentar(nome.upper(), lambda c=cod: monthly_index(c))
        if r:
            idx[nome] = r
        elif antigo and nome in antigo:        # mantém o que já estava no arquivo
            idx[nome] = (antigo.get(nome + "S", {}), antigo[nome])
        else:
            raise SystemExit(nome.upper() + " indisponível e sem valor anterior")
    ipca_s, ipca = idx["ipca"]
    inpc_s, inpc = idx["inpc"]
    igpm_s, igpm = idx["igpm"]
    out = {
        "versao": 1,
        "fontes": ("PTAX venda (SGS 1 e Olinda, Banco Central; USD, EUR, CHF, GBP e JPY) · Brent spot EIA via FRED (DCOILBRENTEU) · "
                   "Brent futuro ICE (fechamento) · IPCA (SGS 433), INPC (SGS 188) e IGP-M (SGS 189), Banco Central"),
        "ptax": {"d": br(pt[-1][0]), "v": pt[-1][1], "var": var(pt)},
        "ptaxM": monthly_avg(pt),
        "ptaxD": [[br(d), v] for d, v in pt[-60:]],
        "ptaxH": hist,
        "ipca": ipca, "inpc": inpc, "igpm": igpm,
        "ipcaS": ipca_s, "inpcS": inpc_s, "igpmS": igpm_s,
    }
    if br_:
        out["brent"] = {"d": br(br_[-1][0]), "v": br_[-1][1], "var": var(br_)}
        out["brentM"] = monthly_avg(br_)
        out["brentD"] = [[br(d), v] for d, v in br_[-60:]]
    else:                                      # FRED fora do ar: reaproveita o Brent que já estava no arquivo
        for k in ("brent", "brentM", "brentD"):
            if antigo and k in antigo:
                out[k] = antigo[k]
    ice = tentar("Brent futuro", brent_ice)
    if ice:
        out["brentIce"] = ice
    h = tentar("PTAX intradia", ptax_hoje)
    if h and iso(h["d"]) > pt[-1][0]:
        out["ptaxHoje"] = h
    return out, pt, br_


def dados(o):
    return {k: v for k, v in o.items() if k not in ("atualizado",)}


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "indices.json")
    try:
        antigo = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        antigo = None
    novo, pt, br_ = build(antigo)
    if antigo and dados(antigo) == dados(novo):
        print("sem mudanças")
        return
    novo["atualizado"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(novo, f, ensure_ascii=False, separators=(",", ":"))
    for nome, rows in (("ptax", pt), ("brent", br_)):          # CSV simples para Power BI e Excel
        if not rows:
            continue
        with open(os.path.join(OUT_DIR, nome + ".csv"), "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["data", "valor"])
            w.writerows(rows)
    with open(os.path.join(OUT_DIR, "ptax_recente.csv"), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)                      # últimas 15 cotações de cada moeda (arquivo pequeno, fácil de ler)
        w.writerow(["moeda", "data", "venda"])
        for m, rows in novo["ptaxH"].items():
            for d, v in rows[-15:]:
                w.writerow([m, d, v])
    print("atualizado:", novo["atualizado"], "· PTAX", novo["ptax"], "· Brent", novo.get("brent"),
          "· moedas", {k: len(v) for k, v in novo["ptaxH"].items()})


if __name__ == "__main__":
    main()
