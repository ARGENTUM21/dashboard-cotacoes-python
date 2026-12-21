# Dashboard de cotações em Python

![Dashboard de Cotações](docs/capa.svg)

![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue) [![testes](https://github.com/ARGENTUM21/dashboard-cotacoes-python/actions/workflows/testes.yml/badge.svg)](https://github.com/ARGENTUM21/dashboard-cotacoes-python/actions/workflows/testes.yml) ![licença MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-green) ![testes](https://img.shields.io/badge/testes-22%20testes-brightgreen)

Dashboard de cotações de câmbio (USD/BRL por padrão) feito **só com a
biblioteca padrão do Python**: busca a cotação na
[AwesomeAPI](https://docs.awesomeapi.com.br/api-de-moedas) (pública, sem
chave), guarda o histórico em **SQLite**, calcula estatísticas do período
(mínima, máxima, média e variação %) e gera um **dashboard HTML estático**
com gráfico **SVG inline** — sem CDN, sem JavaScript e sem nenhuma
dependência para instalar. O arquivo gerado abre em qualquer navegador,
inclusive offline.

É a evolução do meu projeto
[consumo-api-rest-python](https://github.com/ARGENTUM21/consumo-api-rest-python):
lá o foco era buscar → validar → persistir (CSV/SQLite, com `requests`);
aqui o histórico vira produto — estatísticas e visualização — e nem o
`requests` é mais necessário (`urllib` dá conta).

Projeto de estudo/portfólio. Sou desenvolvedor Python (ADS, Estácio), de
Aracaju/SE, focado em automação de processos, APIs e IA aplicada a
finanças.

## Como rodar

Não precisa instalar nada além do Python 3.10+:

```bash
# 1) Sem rede, para ver funcionando: série fictícia de exemplo (30 dias)
python dashboard.py dashboard --demo
# -> gera dashboard.html (abra no navegador) e cotacoes.db

# 2) Com dados reais: busca a cotação atual e salva no histórico
python dashboard.py atualizar
python dashboard.py dashboard     # regenera o dashboard com o histórico
python dashboard.py resumo        # estatísticas no terminal
```

Saída do modo de exemplo (valores fictícios, só para demonstração):

```text
$ python dashboard.py atualizar --demo
Série de EXEMPLO (fictícia) gravada: 30 cotações de USD-BRL em cotacoes.db.
Última da série: USD-BRL: compra R$ 5.5353 | venda R$ 5.5365 | variação +0.56%

$ python dashboard.py resumo
Resumo USD-BRL (dados de EXEMPLO, fictícios)
  Cotações no período : 30 (2026-11-20T22:35:19+00:00 → 2026-12-19T22:35:19+00:00)
  Atual (compra)      : R$ 5.5353
  Mínima / Máxima     : R$ 5.3641 / R$ 5.5494
  Média               : R$ 5.4585
  Variação no período : +2.51%
```

Cada `atualizar` acrescenta uma cotação ao SQLite, então rodar em
agendamento (cron/Agendador de Tarefas) monta o histórico ao longo do
tempo — e o gráfico fica mais interessante a cada coleta.

## Comandos

| Comando | O que faz |
| --- | --- |
| `python dashboard.py atualizar` | Busca a cotação na API e salva no SQLite |
| `python dashboard.py dashboard` | Gera `dashboard.html` a partir do histórico |
| `python dashboard.py resumo` | Estatísticas do período no terminal (`--json` para JSON) |

Opções comuns aos três comandos:

- `--par EUR-BRL` — outro par suportado pela API (formato `AAA-BBB`);
- `--db caminho.db` — arquivo SQLite do histórico (padrão: `cotacoes.db`);
- `--demo [--dias N]` — usa a série **fictícia** de exemplo (offline) em
  vez da API; nos comandos `dashboard`/`resumo`, grava a série antes;
- `-v/--verbose` — logs detalhados, incluindo as repetições do retry.

E específicas: `dashboard --saida arquivo.html --limite N` e
`resumo --limite N --json`. Veja tudo com `python dashboard.py --help` e
`python dashboard.py <comando> --help`.

## O que o projeto faz

1. **Busca com resiliência** — valida o par (`AAA-BBB`) antes da rede,
   chama a API com timeout e **retry com backoff** (0,5s, 1s, 2s...) nas
   falhas transitórias (rede/timeout/HTTP 5xx). HTTP 4xx — ex.: par
   inexistente — não é repetido, porque repetir não mudaria a resposta.
   Erro de rede, HTTP ou resposta inesperada vira uma exceção própria
   (`ErroCotacao`) com mensagem clara e código de saída 1;
2. **Persiste** em SQLite com a origem de cada registro (`api` ou
   `exemplo`), e relê o histórico filtrado por par, em ordem cronológica;
3. **Estatísticas** do período sobre o preço de compra: atual, mínima,
   máxima, média e variação % entre a primeira e a última cotação;
4. **Dashboard HTML estático** num arquivo único e autossuficiente: CSS
   inline, gráfico de linha em SVG gerado pelo próprio Python (escalado
   para a série, com grade e rótulos), cartões de estatísticas e tabela
   das últimas cotações. Nenhum recurso externo é carregado;
5. **Modo demo offline** (`--demo`): série fictícia determinística
   (senoide + tendência suave) para demonstrar sem rede. É sempre
   rotulada como exemplo — no banco (`origem = 'exemplo'`), no terminal
   e num aviso visível no dashboard — e rodar de novo substitui a série
   anterior sem duplicar nem apagar cotações reais.

## Fonte dos dados e limitações

- As cotações reais vêm da [AwesomeAPI](https://docs.awesomeapi.com.br/api-de-moedas),
  API pública e gratuita, sem chave. A disponibilidade e a precisão são
  as da fonte; este projeto apenas consome, armazena e exibe.
- O histórico é o que **você** coletou: sem coletas periódicas, o gráfico
  mostra só os momentos em que `atualizar` rodou. Não há busca de série
  histórica retroativa.
- Os horários são gravados em UTC (ISO 8601).
- A série `--demo` é **fictícia**: não representa cotação real, passada
  ou futura, e nunca deve ser confundida com dado de mercado.
- Conteúdo apenas informativo, para estudo: **não é recomendação de
  investimento**, nem análise ou previsão de câmbio.

## Testes

```bash
python -m unittest -v
```

São **22 testes**, todos offline: a resposta da API é uma fixture no
formato real da AwesomeAPI, o `abrir`/`espera` da busca são injetados
(nenhum teste acessa a rede nem dorme de verdade) e o SQLite é sempre um
arquivo temporário. Cobrem validação do par, interpretação da resposta,
retry (rede e 5xx), 4xx sem repetição, JSON inválido, persistência e
leitura do histórico, série de exemplo (determinística, rotulada, sem
duplicar), estatísticas, geração do SVG (inclusive série plana e de um
ponto), HTML sem recursos externos com aviso de exemplo, e a CLI
(`atualizar`/`dashboard`/`resumo`, `--demo`, `--json` e erros com código
de saída 1).

## Estrutura

```text
dashboard.py        # núcleo + CLI (só biblioteca padrão)
test_dashboard.py   # testes unittest, offline
pyproject.toml      # metadados; zero dependências
LICENSE             # MIT
```

`cotacoes.db` e `dashboard.html` são **gerados localmente** e ficam fora
do versionamento (estão no `.gitignore`): regenere quando quiser com
`python dashboard.py dashboard` (ou `dashboard --demo` para a versão de
exemplo).

## Licença

MIT — veja [LICENSE](LICENSE).
