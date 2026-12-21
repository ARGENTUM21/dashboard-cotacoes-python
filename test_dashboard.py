"""Testes offline do dashboard de cotações.

Nenhum teste acessa a rede: a resposta da AwesomeAPI é uma fixture e o
``abrir``/``espera`` de :func:`dashboard.buscar_cotacao` são injetados.
O SQLite é sempre um arquivo temporário.

Rodar: ``python -m unittest -v``
"""

import io
import json
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import dashboard
from dashboard import ErroCotacao

UTC = timezone.utc
# Fixture no formato real da AwesomeAPI (números como texto).
FIXTURE_API = {
    "USDBRL": {
        "code": "USD", "codein": "BRL", "name": "Dólar Americano/Real Brasileiro",
        "high": "5.4500", "low": "5.4100", "varBid": "0.0190",
        "pctChange": "0.35", "bid": "5.4321", "ask": "5.4330",
        "timestamp": "1766138400", "create_date": "2026-12-19 10:00:00",
    }
}


class RespostaFalsa:
    """Imita o gerenciador de contexto de ``urllib.request.urlopen``."""

    def __init__(self, corpo: bytes):
        self._corpo = corpo

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._corpo


def abrir_ok(url, timeout=None):
    return RespostaFalsa(json.dumps(FIXTURE_API).encode())


def cotacao(compra, coletado_em="2026-12-19T10:00:00+00:00", origem="api",
            par="USD-BRL"):
    return {"par": par, "compra": compra, "venda": compra + 0.001,
            "maxima": compra * 1.01, "minima": compra * 0.99,
            "variacao_pct": 0.1, "coletado_em": coletado_em, "origem": origem}


class TestValidarPar(unittest.TestCase):
    def test_normaliza_minusculas(self):
        self.assertEqual(dashboard.validar_par(" usd-brl "), "USD-BRL")

    def test_par_invalido(self):
        for par in ("USDBRL", "USD/BRL", "US-BRL", "", None):
            with self.assertRaises(ErroCotacao):
                dashboard.validar_par(par)


class TestBuscarCotacao(unittest.TestCase):
    def test_resposta_ok(self):
        c = dashboard.buscar_cotacao("USD-BRL", abrir=abrir_ok,
                                     espera=lambda s: None)
        self.assertEqual(c["par"], "USD-BRL")
        self.assertAlmostEqual(c["compra"], 5.4321)
        self.assertAlmostEqual(c["venda"], 5.4330)
        self.assertAlmostEqual(c["variacao_pct"], 0.35)
        self.assertEqual(c["origem"], "api")

    def test_interpretar_resposta_invalida(self):
        for dados in ({}, {"USDBRL": {"bid": "x"}}, {"EURBRL": {}}, None):
            with self.assertRaises(ErroCotacao):
                dashboard.interpretar_resposta(dados, "USD-BRL")

    def test_json_invalido(self):
        abrir = lambda url, timeout=None: RespostaFalsa(b"nao-e-json")
        with self.assertRaises(ErroCotacao):
            dashboard.buscar_cotacao(abrir=abrir, espera=lambda s: None)

    def test_retry_rede_depois_funciona(self):
        chamadas, esperas = [], []

        def abrir(url, timeout=None):
            chamadas.append(url)
            if len(chamadas) < 3:
                raise urllib.error.URLError("sem rede")
            return RespostaFalsa(json.dumps(FIXTURE_API).encode())

        c = dashboard.buscar_cotacao(abrir=abrir, espera=esperas.append)
        self.assertAlmostEqual(c["compra"], 5.4321)
        self.assertEqual(len(chamadas), 3)
        self.assertEqual(esperas, [0.5, 1.0])  # backoff dobra

    def test_retry_esgota_tentativas(self):
        def abrir(url, timeout=None):
            raise TimeoutError("timeout")

        with self.assertRaises(ErroCotacao):
            dashboard.buscar_cotacao(abrir=abrir, tentativas=2,
                                     espera=lambda s: None)

    def test_http_5xx_repete_e_4xx_nao(self):
        chamadas = []

        def abrir_503_depois_ok(url, timeout=None):
            chamadas.append(1)
            if len(chamadas) == 1:
                raise urllib.error.HTTPError(url, 503, "indisponível", None, None)
            return RespostaFalsa(json.dumps(FIXTURE_API).encode())

        c = dashboard.buscar_cotacao(abrir=abrir_503_depois_ok,
                                     espera=lambda s: None)
        self.assertAlmostEqual(c["compra"], 5.4321)
        self.assertEqual(len(chamadas), 2)

        chamadas_404 = []

        def abrir_404(url, timeout=None):
            chamadas_404.append(1)
            raise urllib.error.HTTPError(url, 404, "não encontrado", None, None)

        with self.assertRaises(ErroCotacao):
            dashboard.buscar_cotacao(abrir=abrir_404, espera=lambda s: None)
        self.assertEqual(len(chamadas_404), 1)  # 4xx não repete


class TestSqlite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "cotacoes.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_salvar_e_ler_em_ordem_cronologica(self):
        dashboard.salvar_sqlite(cotacao(5.40, "2026-12-17T10:00:00+00:00"), self.db)
        dashboard.salvar_sqlite(cotacao(5.50, "2026-12-18T10:00:00+00:00"), self.db)
        historico = dashboard.ler_historico(self.db)
        self.assertEqual([c["compra"] for c in historico], [5.40, 5.50])

    def test_limite_e_filtro_por_par(self):
        for i in range(5):
            dashboard.salvar_sqlite(cotacao(5.0 + i), self.db)
        dashboard.salvar_sqlite(cotacao(6.0, par="EUR-BRL"), self.db)
        self.assertEqual(len(dashboard.ler_historico(self.db, limite=3)), 3)
        eur = dashboard.ler_historico(self.db, par="EUR-BRL")
        self.assertEqual([c["compra"] for c in eur], [6.0])

    def test_banco_inexistente_e_limite_invalido(self):
        with self.assertRaises(ErroCotacao):
            dashboard.ler_historico(self.db)
        dashboard.salvar_sqlite(cotacao(5.4), self.db)
        with self.assertRaises(ErroCotacao):
            dashboard.ler_historico(self.db, limite=0)


class TestSerieExemplo(unittest.TestCase):
    def test_deterministica_rotulada_e_crescente_no_tempo(self):
        fim = datetime(2026, 12, 19, tzinfo=UTC)
        a = dashboard.gerar_serie_exemplo(dias=30, fim=fim)
        b = dashboard.gerar_serie_exemplo(dias=30, fim=fim)
        self.assertEqual(a, b)
        self.assertEqual(len(a), 30)
        self.assertTrue(all(c["origem"] == "exemplo" for c in a))
        datas = [c["coletado_em"] for c in a]
        self.assertEqual(datas, sorted(datas))

    def test_semear_nao_duplica_nem_apaga_dados_reais(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cotacoes.db"
            dashboard.salvar_sqlite(cotacao(5.99), db)  # cotação "real"
            dashboard.semear_exemplo(db, dias=10)
            dashboard.semear_exemplo(db, dias=10)  # rodar de novo não duplica
            historico = dashboard.ler_historico(db, limite=100)
            exemplos = [c for c in historico if c["origem"] == "exemplo"]
            reais = [c for c in historico if c["origem"] == "api"]
            self.assertEqual(len(exemplos), 10)
            self.assertEqual([c["compra"] for c in reais], [5.99])


class TestEstatisticas(unittest.TestCase):
    def test_valores(self):
        serie = [cotacao(5.00), cotacao(5.50), cotacao(5.25)]
        s = dashboard.estatisticas(serie)
        self.assertEqual(s["quantidade"], 3)
        self.assertAlmostEqual(s["atual"], 5.25)
        self.assertAlmostEqual(s["minima"], 5.00)
        self.assertAlmostEqual(s["maxima"], 5.50)
        self.assertAlmostEqual(s["media"], 5.25)
        self.assertAlmostEqual(s["variacao_periodo_pct"], 5.0)
        self.assertFalse(s["exemplo"])

    def test_um_ponto_e_serie_vazia(self):
        s = dashboard.estatisticas([cotacao(5.40, origem="exemplo")])
        self.assertAlmostEqual(s["variacao_periodo_pct"], 0.0)
        self.assertTrue(s["exemplo"])
        with self.assertRaises(ErroCotacao):
            dashboard.estatisticas([])


class TestSvgEHtml(unittest.TestCase):
    def test_svg_pontos_e_casos_limite(self):
        serie = [cotacao(5.0), cotacao(5.5), cotacao(5.25)]
        svg = dashboard.gerar_svg(serie)
        self.assertIn("<svg", svg)
        self.assertIn("<polyline", svg)
        pontos = svg.split('points="')[1].split('"')[0].split()
        self.assertEqual(len(pontos), 3)
        # Um ponto só e série plana não podem quebrar (divisão por zero).
        self.assertIn("<polyline", dashboard.gerar_svg([cotacao(5.4)]))
        self.assertIn("<polyline",
                      dashboard.gerar_svg([cotacao(5.4), cotacao(5.4)]))
        with self.assertRaises(ErroCotacao):
            dashboard.gerar_svg([])

    def test_html_completo_sem_recursos_externos(self):
        serie = dashboard.gerar_serie_exemplo(
            dias=10, fim=datetime(2026, 12, 19, tzinfo=UTC))
        pagina = dashboard.gerar_dashboard(serie, gerado_em="2026-12-19T12:00:00+00:00")
        self.assertIn("<!DOCTYPE html>", pagina)
        self.assertIn("<svg", pagina)
        self.assertIn("USD-BRL", pagina)
        self.assertIn("Média do período", pagina)
        self.assertIn("não é recomendação de investimento", pagina)
        # Autossuficiente: sem script, sem CDN, sem recurso externo.
        self.assertNotIn("<script", pagina)
        self.assertNotIn("src=", pagina)
        self.assertNotIn("cdn", pagina.lower())

    def test_html_rotula_exemplo_e_nao_rotula_real(self):
        exemplo = dashboard.gerar_dashboard([cotacao(5.4, origem="exemplo")])
        self.assertIn("Dados de <strong>exemplo</strong>", exemplo)
        real = dashboard.gerar_dashboard([cotacao(5.4, origem="api")])
        self.assertNotIn("aviso-exemplo\">⚠", real)


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "cotacoes.db")
        self.saida = str(Path(self.tmp.name) / "dashboard.html")

    def tearDown(self):
        self.tmp.cleanup()

    def rodar(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            codigo = dashboard.main(argv)
        return codigo, out.getvalue(), err.getvalue()

    def test_atualizar_demo_e_resumo_json(self):
        codigo, out, _ = self.rodar(
            ["atualizar", "--demo", "--dias", "10", "--db", self.db])
        self.assertEqual(codigo, 0)
        self.assertIn("EXEMPLO", out)

        codigo, out, _ = self.rodar(["resumo", "--json", "--db", self.db])
        self.assertEqual(codigo, 0)
        stats = json.loads(out)
        self.assertEqual(stats["quantidade"], 10)
        self.assertTrue(stats["exemplo"])

    def test_dashboard_demo_gera_arquivo(self):
        codigo, out, _ = self.rodar(
            ["dashboard", "--demo", "--dias", "15",
             "--db", self.db, "--saida", self.saida])
        self.assertEqual(codigo, 0)
        pagina = Path(self.saida).read_text(encoding="utf-8")
        self.assertIn("<svg", pagina)
        self.assertIn("exemplo", pagina)

    def test_atualizar_real_com_api_mockada(self):
        falsa = cotacao(5.4321)
        with mock.patch.object(dashboard, "buscar_cotacao", return_value=falsa):
            codigo, out, _ = self.rodar(["atualizar", "--db", self.db])
        self.assertEqual(codigo, 0)
        self.assertIn("5.4321", out)
        self.assertEqual(len(dashboard.ler_historico(self.db)), 1)

    def test_erros_retornam_1(self):
        # Dashboard/resumo sem banco e par inválido: erro claro, código 1.
        codigo, _, err = self.rodar(["dashboard", "--db", self.db,
                                     "--saida", self.saida])
        self.assertEqual(codigo, 1)
        self.assertIn("Erro:", err)

        codigo, _, err = self.rodar(["resumo", "--db", self.db])
        self.assertEqual(codigo, 1)

        codigo, _, err = self.rodar(["atualizar", "--par", "invalido",
                                     "--db", self.db])
        self.assertEqual(codigo, 1)
        self.assertIn("Par inválido", err)

        # Falha de rede na atualização também vira código 1, sem traceback.
        with mock.patch.object(dashboard, "buscar_cotacao",
                               side_effect=ErroCotacao("Falha ao chamar a API")):
            codigo, _, err = self.rodar(["atualizar", "--db", self.db])
        self.assertEqual(codigo, 1)
        self.assertIn("Falha ao chamar a API", err)


if __name__ == "__main__":
    unittest.main()
