"""Dashboard de cotações em Python — só biblioteca padrão.

Evolução do projeto ``consumo-api-rest-python``: além de buscar a cotação
(USD/BRL por padrão) na AwesomeAPI e guardar o histórico em SQLite, este
projeto calcula estatísticas do período e gera um **dashboard HTML
estático** com gráfico SVG inline — sem CDN, sem JavaScript e sem nenhuma
dependência externa, então o arquivo gerado abre em qualquer navegador,
inclusive offline.

Uso:
    python dashboard.py atualizar              # busca na API e salva no SQLite
    python dashboard.py atualizar --demo       # sem rede: série fictícia de exemplo
    python dashboard.py dashboard              # gera dashboard.html do histórico
    python dashboard.py dashboard --demo       # seed de exemplo + dashboard.html
    python dashboard.py resumo                 # estatísticas no terminal
    python dashboard.py resumo --json          # estatísticas em JSON

Os dados de exemplo (``--demo``) são fictícios, gerados localmente e
sempre rotulados como exemplo — no banco (``origem = 'exemplo'``), no
terminal e no próprio dashboard. Nunca são apresentados como cotação real.
"""

import argparse
import html
import json
import logging
import math
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_URL = "https://economia.awesomeapi.com.br/json/last/{par}"
TIMEOUT = 10

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())  # quem configura a saída é o main()

# Par no formato AAA-BBB (ex.: USD-BRL, EUR-BRL).
_PADRAO_PAR = re.compile(r"^[A-Z]{3}-[A-Z]{3}$")

CAMPOS = ("par", "compra", "venda", "maxima", "minima",
          "variacao_pct", "coletado_em", "origem")


class ErroCotacao(Exception):
    """Erro esperado ao buscar, interpretar ou ler cotações."""


# --------------------------------------------------------------------------
# Busca na API (urllib, com timeout e retry simples)
# --------------------------------------------------------------------------

def validar_par(par: str) -> str:
    """Valida e normaliza o par (``usd-brl`` vira ``USD-BRL``).

    Levanta :class:`ErroCotacao` se o formato não for ``AAA-BBB``,
    antes de qualquer chamada de rede.
    """
    normalizado = par.strip().upper() if isinstance(par, str) else ""
    if not _PADRAO_PAR.match(normalizado):
        raise ErroCotacao(
            f"Par inválido: {par!r}. Use o formato AAA-BBB (ex.: USD-BRL)."
        )
    return normalizado


def interpretar_resposta(dados, par: str, coletado_em: str | None = None) -> dict:
    """Normaliza o JSON da AwesomeAPI para o dict interno de cotação.

    A API devolve algo como ``{"USDBRL": {"bid": "5.43", "ask": "5.44",
    "high": "5.45", "low": "5.41", "pctChange": "0.35", ...}}`` — todos os
    números como texto. Qualquer formato diferente vira
    :class:`ErroCotacao` com mensagem clara.
    """
    par = validar_par(par)
    try:
        item = dados[par.replace("-", "")]
        return {
            "par": par,
            "compra": float(item["bid"]),
            "venda": float(item["ask"]),
            "maxima": float(item["high"]),
            "minima": float(item["low"]),
            "variacao_pct": float(item["pctChange"]),
            "coletado_em": coletado_em
            or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "origem": "api",
        }
    except (ValueError, KeyError, TypeError) as exc:
        raise ErroCotacao(f"Resposta inesperada da API: {exc}") from exc


def buscar_cotacao(
    par: str = "USD-BRL",
    abrir=None,
    tentativas: int = 3,
    espera=time.sleep,
    atraso_base: float = 0.5,
    timeout: float = TIMEOUT,
) -> dict:
    """Busca a cotação do par na AwesomeAPI e devolve o dict normalizado.

    Falhas transitórias (erro de rede/timeout ou HTTP 5xx) são repetidas
    até ``tentativas`` vezes, com backoff exponencial: espera
    ``atraso_base``, depois ``2 * atraso_base``, ``4 * atraso_base``...
    Erros HTTP 4xx (ex.: par inexistente) não são repetidos, pois repetir
    não mudaria a resposta.

    ``abrir`` e ``espera`` são injetáveis para os testes rodarem offline
    e sem dormir de verdade: ``abrir(url, timeout=...)`` deve devolver um
    gerenciador de contexto cuja ``read()`` retorne os bytes da resposta
    (a assinatura de ``urllib.request.urlopen``).
    """
    par = validar_par(par)
    if tentativas < 1:
        raise ErroCotacao(f"tentativas deve ser >= 1 (recebido: {tentativas}).")
    abrir = abrir or urllib.request.urlopen
    url = API_URL.format(par=par)

    corpo = None
    for tentativa in range(1, tentativas + 1):
        try:
            logger.debug("GET %s (tentativa %d/%d)", url, tentativa, tentativas)
            with abrir(url, timeout=timeout) as resposta:
                corpo = resposta.read()
            break
        except urllib.error.HTTPError as exc:
            if 500 <= exc.code < 600 and tentativa < tentativas:
                _aguardar(tentativa, tentativas, atraso_base, espera,
                          f"HTTP {exc.code}")
                continue
            raise ErroCotacao(f"Falha ao chamar a API: HTTP {exc.code} ({exc.reason})") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if tentativa < tentativas:
                _aguardar(tentativa, tentativas, atraso_base, espera, str(exc))
                continue
            raise ErroCotacao(f"Falha ao chamar a API: {exc}") from exc

    try:
        dados = json.loads(corpo)
    except (ValueError, TypeError) as exc:
        raise ErroCotacao(f"Resposta inesperada da API: JSON inválido ({exc})") from exc

    cotacao = interpretar_resposta(dados, par)
    logger.info("%s: compra %.4f | venda %.4f",
                par, cotacao["compra"], cotacao["venda"])
    return cotacao


def _aguardar(tentativa, tentativas, atraso_base, espera, motivo) -> None:
    """Loga a falha transitória e espera o backoff antes de repetir."""
    atraso = atraso_base * (2 ** (tentativa - 1))
    logger.warning(
        "Falha transitória (%s) na tentativa %d/%d; repetindo em %.1fs...",
        motivo, tentativa, tentativas, atraso,
    )
    espera(atraso)


# --------------------------------------------------------------------------
# Histórico em SQLite
# --------------------------------------------------------------------------

def _conectar(caminho) -> sqlite3.Connection:
    conn = sqlite3.connect(caminho)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS cotacoes (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               par TEXT NOT NULL,
               compra REAL NOT NULL,
               venda REAL NOT NULL,
               maxima REAL NOT NULL,
               minima REAL NOT NULL,
               variacao_pct REAL NOT NULL,
               coletado_em TEXT NOT NULL,
               origem TEXT NOT NULL DEFAULT 'api')"""
    )
    return conn


def salvar_sqlite(cotacao: dict, caminho) -> None:
    """Acrescenta uma cotação ao histórico SQLite (cria o banco se preciso)."""
    salvar_muitas([cotacao], caminho)


def salvar_muitas(cotacoes, caminho) -> None:
    """Acrescenta várias cotações de uma vez, numa única transação."""
    linhas = [{campo: c.get(campo, "api" if campo == "origem" else None)
               for campo in CAMPOS} for c in cotacoes]
    with _conectar(caminho) as conn:
        conn.executemany(
            "INSERT INTO cotacoes (par, compra, venda, maxima, minima,"
            " variacao_pct, coletado_em, origem) VALUES (:par, :compra,"
            " :venda, :maxima, :minima, :variacao_pct, :coletado_em, :origem)",
            linhas,
        )
    logger.debug("%d cotação(ões) salva(s) no SQLite %s", len(linhas), caminho)


def ler_historico(caminho, par: str = "USD-BRL", limite: int = 90) -> list:
    """Devolve até ``limite`` cotações do par, da mais antiga à mais recente.

    Não chama a API. Levanta :class:`ErroCotacao` se o banco não existir
    ou se ``limite`` não for positivo. Banco existente sem registros do
    par devolve lista vazia (quem chama decide a mensagem).
    """
    par = validar_par(par)
    caminho = Path(caminho)
    if limite < 1:
        raise ErroCotacao(f"--limite deve ser >= 1 (recebido: {limite}).")
    if not caminho.exists():
        raise ErroCotacao(
            f"Banco de dados não encontrado: {caminho}. "
            "Rode 'atualizar' primeiro (ou 'atualizar --demo' para a série "
            "fictícia de exemplo)."
        )
    try:
        with _conectar(caminho) as conn:
            linhas = conn.execute(
                "SELECT par, compra, venda, maxima, minima, variacao_pct,"
                " coletado_em, origem FROM cotacoes WHERE par = ?"
                " ORDER BY id DESC LIMIT ?",
                (par, limite),
            ).fetchall()
    except sqlite3.Error as exc:
        raise ErroCotacao(
            f"Não foi possível ler o histórico de {caminho}: {exc}."
        ) from exc
    return [dict(linha) for linha in reversed(linhas)]


# --------------------------------------------------------------------------
# Série fictícia de exemplo (--demo, offline)
# --------------------------------------------------------------------------

def gerar_serie_exemplo(par: str = "USD-BRL", dias: int = 30,
                        fim: datetime | None = None) -> list:
    """Gera uma série **fictícia** e determinística para demonstração.

    Os valores são inventados (senoide + tendência suave em torno de
    R$ 5,40) — servem só para ver o dashboard funcionando sem rede e são
    marcados com ``origem = 'exemplo'``. Não representam cotação real,
    passada ou futura.
    """
    par = validar_par(par)
    if dias < 1:
        raise ErroCotacao(f"--dias deve ser >= 1 (recebido: {dias}).")
    fim = fim or datetime.now(timezone.utc)
    serie = []
    anterior = None
    for i in range(dias):
        dia = fim - timedelta(days=dias - 1 - i)
        compra = 5.40 + 0.12 * math.sin(i / 4.5) + 0.004 * i
        variacao = 0.0 if anterior is None else (compra / anterior - 1) * 100
        serie.append({
            "par": par,
            "compra": round(compra, 4),
            "venda": round(compra + 0.0012, 4),
            "maxima": round(compra * 1.004, 4),
            "minima": round(compra * 0.996, 4),
            "variacao_pct": round(variacao, 2),
            "coletado_em": dia.isoformat(timespec="seconds"),
            "origem": "exemplo",
        })
        anterior = compra
    return serie


def semear_exemplo(caminho, par: str = "USD-BRL", dias: int = 30) -> list:
    """Grava a série de exemplo no SQLite, substituindo a anterior do par.

    Apagar só os registros ``origem = 'exemplo'`` do par faz rodar
    ``--demo`` várias vezes sem duplicar a série — e nunca toca em
    cotações reais coletadas da API.
    """
    par = validar_par(par)
    serie = gerar_serie_exemplo(par, dias)
    with _conectar(caminho) as conn:
        conn.execute(
            "DELETE FROM cotacoes WHERE par = ? AND origem = 'exemplo'", (par,)
        )
    salvar_muitas(serie, caminho)
    return serie


# --------------------------------------------------------------------------
# Estatísticas do período
# --------------------------------------------------------------------------

def estatisticas(cotacoes: list) -> dict:
    """Resumo da série (preço de compra): atual, mín, máx, média e variação.

    ``variacao_periodo_pct`` compara a última cotação com a primeira do
    período. Levanta :class:`ErroCotacao` para série vazia.
    """
    if not cotacoes:
        raise ErroCotacao("Sem cotações no período para calcular estatísticas.")
    compras = [c["compra"] for c in cotacoes]
    primeira, ultima = compras[0], compras[-1]
    return {
        "par": cotacoes[-1]["par"],
        "quantidade": len(cotacoes),
        "atual": ultima,
        "minima": min(compras),
        "maxima": max(compras),
        "media": sum(compras) / len(compras),
        "variacao_periodo_pct": (ultima / primeira - 1) * 100 if primeira else 0.0,
        "primeiro_em": cotacoes[0]["coletado_em"],
        "ultimo_em": cotacoes[-1]["coletado_em"],
        "exemplo": any(c.get("origem") == "exemplo" for c in cotacoes),
    }


# --------------------------------------------------------------------------
# Dashboard HTML estático com gráfico SVG inline (sem CDN, sem JS)
# --------------------------------------------------------------------------

def gerar_svg(cotacoes: list, largura: int = 920, altura: int = 320) -> str:
    """Gráfico de linha (compra) em SVG inline, escalado para a série.

    Trata série de um ponto só e série plana (sem divisão por zero):
    nesses casos o intervalo vertical ganha uma folga artificial.
    """
    if not cotacoes:
        raise ErroCotacao("Sem cotações para desenhar o gráfico.")
    margem_esq, margem_dir, margem_topo, margem_base = 64, 16, 16, 36
    area_l = largura - margem_esq - margem_dir
    area_a = altura - margem_topo - margem_base

    valores = [c["compra"] for c in cotacoes]
    vmin, vmax = min(valores), max(valores)
    folga = (vmax - vmin) * 0.08 or max(abs(vmax) * 0.01, 0.01)
    vmin, vmax = vmin - folga, vmax + folga

    def x(i):
        if len(valores) == 1:
            return margem_esq + area_l / 2
        return margem_esq + area_l * i / (len(valores) - 1)

    def y(v):
        return margem_topo + area_a * (1 - (v - vmin) / (vmax - vmin))

    pontos = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(valores))
    # Linhas de grade horizontais: mínimo, média do intervalo e máximo reais.
    grade = []
    for v in (min(valores), (min(valores) + max(valores)) / 2, max(valores)):
        grade.append(
            f'<line x1="{margem_esq}" y1="{y(v):.1f}" x2="{largura - margem_dir}"'
            f' y2="{y(v):.1f}" class="grade"/>'
            f'<text x="{margem_esq - 8}" y="{y(v) + 4:.1f}" class="rotulo"'
            f' text-anchor="end">{v:.2f}</text>'
        )
    primeiro = html.escape(str(cotacoes[0]["coletado_em"])[:10])
    ultimo = html.escape(str(cotacoes[-1]["coletado_em"])[:10])
    par = html.escape(str(cotacoes[-1]["par"]))
    return (
        f'<svg viewBox="0 0 {largura} {altura}" role="img"'
        f' aria-label="Gráfico do histórico de compra {par}">'
        + "".join(grade)
        + f'<polyline points="{pontos}" class="linha"/>'
        + f'<circle cx="{x(len(valores) - 1):.1f}" cy="{y(valores[-1]):.1f}"'
          f' r="4" class="ponto"/>'
        + f'<text x="{margem_esq}" y="{altura - 10}" class="rotulo">{primeiro}</text>'
        + f'<text x="{largura - margem_dir}" y="{altura - 10}" class="rotulo"'
          f' text-anchor="end">{ultimo}</text>'
        + "</svg>"
    )


def _brl(valor: float) -> str:
    return f"R$ {valor:.4f}"


def gerar_dashboard(cotacoes: list, gerado_em: str | None = None) -> str:
    """Monta o HTML completo do dashboard a partir do histórico.

    Arquivo único e autossuficiente: CSS inline, gráfico SVG inline,
    nenhum script e nenhum recurso externo — abre offline em qualquer
    navegador. Se a série contém dados de exemplo, um aviso bem visível
    diz que os valores são fictícios.
    """
    stats = estatisticas(cotacoes)
    par = html.escape(stats["par"])
    gerado_em = gerado_em or datetime.now(timezone.utc).isoformat(timespec="seconds")
    sinal = "+" if stats["variacao_periodo_pct"] >= 0 else ""
    classe_var = "alta" if stats["variacao_periodo_pct"] >= 0 else "baixa"

    aviso_exemplo = (
        '<p class="aviso-exemplo">⚠ Dados de <strong>exemplo</strong> '
        "(série fictícia gerada com <code>--demo</code>) — não são cotações "
        "reais.</p>"
        if stats["exemplo"] else ""
    )

    linhas_tabela = "\n".join(
        "<tr>"
        f"<td>{html.escape(str(c['coletado_em']))}</td>"
        f"<td>{_brl(c['compra'])}</td><td>{_brl(c['venda'])}</td>"
        f"<td>{c['variacao_pct']:+.2f}%</td>"
        f"<td>{html.escape(str(c.get('origem', 'api')))}</td></tr>"
        for c in reversed(cotacoes[-15:])
    )

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dashboard de cotações — {par}</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 960px;
         padding: 0 1rem; color: #1a1a2e; background: #f7f7fa; }}
  h1 {{ margin-bottom: .2rem; }}
  .sub {{ color: #555; margin-top: 0; }}
  .aviso-exemplo {{ background: #fff3cd; border: 1px solid #e6c200;
                    border-radius: 8px; padding: .8rem 1rem; }}
  .cartoes {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
              gap: 1rem; margin: 1.2rem 0; }}
  .cartao {{ background: #fff; border: 1px solid #e2e2ea; border-radius: 10px;
             padding: 1rem; }}
  .cartao .rot {{ color: #666; font-size: .85rem; text-transform: uppercase;
                  letter-spacing: .04em; }}
  .cartao .val {{ font-size: 1.35rem; font-weight: 700; margin-top: .3rem; }}
  .alta {{ color: #0a7d33; }} .baixa {{ color: #c0392b; }}
  .grafico {{ background: #fff; border: 1px solid #e2e2ea; border-radius: 10px;
              padding: 1rem; }}
  svg {{ width: 100%; height: auto; }}
  .linha {{ fill: none; stroke: #2563eb; stroke-width: 2.5;
            stroke-linejoin: round; stroke-linecap: round; }}
  .ponto {{ fill: #2563eb; }}
  .grade {{ stroke: #e5e5ee; stroke-width: 1; }}
  .rotulo {{ font-size: 12px; fill: #666; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff;
           border: 1px solid #e2e2ea; border-radius: 10px; overflow: hidden; }}
  th, td {{ padding: .55rem .8rem; text-align: left; border-bottom: 1px solid #eee; }}
  th {{ background: #eef1f8; }}
  footer {{ color: #666; font-size: .9rem; margin-top: 1.5rem; }}
</style>
</head>
<body>
<h1>Dashboard de cotações — {par}</h1>
<p class="sub">Histórico de {stats['quantidade']} cotação(ões), de
{html.escape(str(stats['primeiro_em']))} a {html.escape(str(stats['ultimo_em']))}.
Gerado em {html.escape(str(gerado_em))}.</p>
{aviso_exemplo}
<section class="cartoes">
  <div class="cartao"><div class="rot">Atual (compra)</div>
    <div class="val">{_brl(stats['atual'])}</div></div>
  <div class="cartao"><div class="rot">Mínima do período</div>
    <div class="val">{_brl(stats['minima'])}</div></div>
  <div class="cartao"><div class="rot">Máxima do período</div>
    <div class="val">{_brl(stats['maxima'])}</div></div>
  <div class="cartao"><div class="rot">Média do período</div>
    <div class="val">{_brl(stats['media'])}</div></div>
  <div class="cartao"><div class="rot">Variação no período</div>
    <div class="val {classe_var}">{sinal}{stats['variacao_periodo_pct']:.2f}%</div></div>
</section>
<section class="grafico">
{gerar_svg(cotacoes)}
</section>
<h2>Últimas cotações</h2>
<table>
<thead><tr><th>Coletado em</th><th>Compra</th><th>Venda</th>
<th>Variação</th><th>Origem</th></tr></thead>
<tbody>
{linhas_tabela}
</tbody>
</table>
<footer>
<p>Fonte das cotações reais: <a href="https://docs.awesomeapi.com.br/api-de-moedas">AwesomeAPI</a>
(API pública, sem chave). Projeto de estudo/portfólio de Gianlucas Santos
(dev Python/ADS, IA aplicada a finanças). Conteúdo apenas informativo —
<strong>não é recomendação de investimento</strong>.</p>
</footer>
</body>
</html>
"""


def escrever_dashboard(caminho_db, saida, par: str = "USD-BRL",
                       limite: int = 90) -> Path:
    """Lê o histórico do SQLite e grava o ``dashboard.html``. Devolve o caminho."""
    cotacoes = ler_historico(caminho_db, par, limite)
    if not cotacoes:
        raise ErroCotacao(
            f"Nenhuma cotação de {validar_par(par)} em {caminho_db}. "
            "Rode 'atualizar' primeiro (ou use --demo)."
        )
    saida = Path(saida)
    saida.write_text(gerar_dashboard(cotacoes), encoding="utf-8")
    return saida


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _formatar_cotacao(cotacao: dict) -> str:
    return (
        f"{cotacao['par']}: compra {_brl(cotacao['compra'])} | "
        f"venda {_brl(cotacao['venda'])} | "
        f"variação {cotacao['variacao_pct']:+.2f}%"
    )


def _formatar_resumo(stats: dict) -> str:
    rotulo = " (dados de EXEMPLO, fictícios)" if stats["exemplo"] else ""
    return "\n".join([
        f"Resumo {stats['par']}{rotulo}",
        f"  Cotações no período : {stats['quantidade']}"
        f" ({stats['primeiro_em']} → {stats['ultimo_em']})",
        f"  Atual (compra)      : {_brl(stats['atual'])}",
        f"  Mínima / Máxima     : {_brl(stats['minima'])} / {_brl(stats['maxima'])}",
        f"  Média               : {_brl(stats['media'])}",
        f"  Variação no período : {stats['variacao_periodo_pct']:+.2f}%",
    ])


def _parser() -> argparse.ArgumentParser:
    comum = argparse.ArgumentParser(add_help=False)
    comum.add_argument("--par", default="USD-BRL",
                       help="Par de moedas (ex.: USD-BRL, EUR-BRL)")
    comum.add_argument("--db", default="cotacoes.db",
                       help="Arquivo SQLite do histórico (padrão: cotacoes.db)")
    comum.add_argument("--demo", action="store_true",
                       help="Usa a série fictícia de exemplo (offline, "
                            "rotulada como exemplo) em vez da API")
    comum.add_argument("--dias", type=int, default=30,
                       help="Dias da série de exemplo com --demo (padrão: 30)")
    comum.add_argument("-v", "--verbose", action="store_true",
                       help="Mostra logs detalhados (inclui as repetições do retry)")

    parser = argparse.ArgumentParser(
        description="Dashboard de cotações: AwesomeAPI → SQLite → HTML/SVG, "
                    "só com a biblioteca padrão.")
    sub = parser.add_subparsers(dest="comando", required=True)

    sub.add_parser("atualizar", parents=[comum],
                   help="Busca a cotação atual e salva no SQLite "
                        "(--demo: grava a série fictícia de exemplo)")

    p_dash = sub.add_parser("dashboard", parents=[comum],
                            help="Gera o dashboard HTML estático do histórico")
    p_dash.add_argument("--saida", default="dashboard.html",
                        help="Arquivo HTML de saída (padrão: dashboard.html)")
    p_dash.add_argument("--limite", type=int, default=90,
                        help="Máx. de cotações recentes no gráfico (padrão: 90)")

    p_resumo = sub.add_parser("resumo", parents=[comum],
                              help="Estatísticas do período no terminal")
    p_resumo.add_argument("--limite", type=int, default=90,
                          help="Máx. de cotações recentes (padrão: 90)")
    p_resumo.add_argument("--json", action="store_true",
                          help="Imprime só o JSON das estatísticas")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        par = validar_par(args.par)
        if args.comando == "atualizar":
            if args.demo:
                serie = semear_exemplo(args.db, par, args.dias)
                print(f"Série de EXEMPLO (fictícia) gravada: {len(serie)} "
                      f"cotações de {par} em {args.db}.")
                print("Última da série: " + _formatar_cotacao(serie[-1]))
            else:
                cotacao = buscar_cotacao(par)
                salvar_sqlite(cotacao, args.db)
                print(_formatar_cotacao(cotacao))
                print(f"Salvo em {args.db}")
            return 0

        if args.demo:
            semear_exemplo(args.db, par, args.dias)

        if args.comando == "dashboard":
            saida = escrever_dashboard(args.db, args.saida, par, args.limite)
            print(f"Dashboard gerado: {saida} "
                  "(HTML estático, abre offline no navegador)")
            return 0

        # resumo
        cotacoes = ler_historico(args.db, par, args.limite)
        if not cotacoes:
            raise ErroCotacao(
                f"Nenhuma cotação de {par} em {args.db}. "
                "Rode 'atualizar' primeiro (ou use --demo)."
            )
        stats = estatisticas(cotacoes)
        if args.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2))
        else:
            print(_formatar_resumo(stats))
        return 0
    except ErroCotacao as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
