# b2bflow — Python + Supabase + Z-API

[![CI](https://github.com/GabrielArcanjo777/b2bflow-python-supabase-zapi-mvp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/GabrielArcanjo777/b2bflow-python-supabase-zapi-mvp/actions/workflows/ci.yml)

Worker em Python que lê até três contatos autorizados numa tabela do Supabase e manda para cada um, via Z-API (WhatsApp), a mensagem:

```txt
Olá, <nome_contato> tudo bem com você?
```

Projeto de estudo. O envio é a parte simples; o que interessa aqui são as travas para **não** mandar mensagem errada, duplicada ou para quem não autorizou.

## O problema

Um script que dispara mensagem real tem três jeitos fáceis de dar errado:

1. rodar sem querer em modo real;
2. rodar duas vezes e mandar duas vezes;
3. vazar a chave do banco ou o telefone de alguém.

Cada trava abaixo responde a um desses.

## Como funciona

```text
.env ──► valida configuração
                 │
Supabase ──► até 3 contatos que ainda não têm linha em deliveries
                 │
             DRY_RUN? ── sim ──► só imprime o que seria enviado
                 │ não (exige LIVE_SEND_CONFIRM=I_UNDERSTAND)
para cada contato:
    grava 'sending' em deliveries ── já existe? ──► pula
                 │
    Z-API send-text
                 ├── ok                      ──► 'sent'
                 ├── contato recusado (4xx)  ──► 'failed', segue para o próximo
                 ├── com certeza não saiu    ──► apaga a linha e para
                 └── não dá para saber       ──► fica 'sending' e para
```

Todo o código está em [`main.py`](main.py); os testes em [`tests/test_main.py`](tests/test_main.py).

## Travas de segurança

| Trava | Onde |
|---|---|
| `DRY_RUN=true` é o padrão; valor inválido para a execução | `get_bool_env` |
| Envio real exige `DRY_RUN=false` **e** `LIVE_SEND_CONFIRM=I_UNDERSTAND` | `require_live_send_confirmation` |
| Chave `anon`/`publishable` do Supabase é recusada | `validate_supabase_backend_key` |
| RLS ligado e acesso de `anon`/`authenticated` revogado nas duas tabelas | `setup.sql` |
| A linha em `deliveries` é gravada **antes** do envio; se a tabela não existir, o worker para | `reserve_delivery` |
| Retry só em `408/425/429` e em timeout de **conexão** | `send_text_message` |
| `5xx` e timeout de **leitura** param o worker: a mensagem pode ter saído | `unknown_result` |
| Telefone mascarado no log (`*********0000`) | `mask_phone` |

## Como rodar

1. No **SQL Editor** do Supabase, execute [`setup.sql`](setup.sql). Ele cria `contacts` e `deliveries` com RLS. Quem já usava uma versão anterior precisa executar de novo.
2. Cadastre só contatos fictícios, seus ou que autorizaram.
3. Configure o ambiente:

```bash
cp .env.example .env          # Windows: copy .env.example .env
python -m venv .venv
source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

4. Preencha o `.env`. `SUPABASE_KEY` precisa ser uma chave **secreta de backend**.
5. Rode em modo seguro (padrão):

```bash
python main.py
```

Saída esperada: uma linha `[DRY_RUN] Nome (*********1234): Olá, Nome tudo bem com você?` por contato.

6. Envio real, só com contatos autorizados — no `.env`:

```env
DRY_RUN=false
LIVE_SEND_CONFIRM=I_UNDERSTAND
```

Cada execução pega os próximos 3 pendentes. Quem já tem linha em `deliveries` não é tentado de novo; para tentar outra vez, confira no WhatsApp e apague a linha.

Variáveis opcionais (`REQUEST_TIMEOUT`, `SEND_DELAY_SECONDS`, `MAX_ATTEMPTS`, `RETRY_BACKOFF_SECONDS`, `DELIVERY_TABLE`) estão em [`.env.example`](.env.example).

## Testes

```bash
python -m unittest discover -s tests -v
```

Os testes não usam rede: Supabase e Z-API são simulados em memória. O CI roda em Python 3.11 e 3.13 e audita as dependências com `pip-audit`.

## Limitações conhecidas

- **Nunca rodou contra Supabase e Z-API reais em ambiente de teste.** Tudo que está verificado está verificado com mocks.
- **Resultado desconhecido pede uma pessoa.** Depois de `5xx` ou timeout de leitura, a linha fica em `sending` e aquele contato espera conferência. O worker não tem como perguntar à Z-API se a mensagem saiu.
- **Lê a tabela inteira a cada execução.** Serve para poucos contatos; para muitos, o filtro teria que ser feito no banco.

## O que eu aprendi

- **Padrão seguro é decisão de projeto.** Deixar `DRY_RUN=true` por padrão e exigir uma confirmação digitada custa uma linha e elimina o pior erro possível.
- **Idempotência precisa de estado.** Avisar "rode só uma vez" no README não impede nada. Uma chave primária em `deliveries.phone` impede.
- **Nem toda falha pode ser repetida.** Repetir um `429` é correto; repetir depois de um `504` ou de um timeout de leitura pode mandar a mensagem duas vezes. A diferença é saber se o pedido chegou ao servidor ([demanda 002](demandas/002-timeout-sem-reenvio/README.md)).
- **Falhar é melhor que duplicar.** Se a tabela de entregas não existe, o worker para em vez de seguir sem controle.
- **Segredo também se protege no código.** Recusar chave `anon` e mascarar telefone no log são verificações pequenas que não dependem de alguém lembrar.

## Estrutura

```text
main.py                 todo o worker
tests/test_main.py      testes com mocks (sem rede)
setup.sql               tabelas, RLS e revogação de acesso público
.env.example            variáveis, sem valores reais
AGENTS.md               regras para quem (pessoa ou agente) for mexer no código
docs/                   histórico, decisões, referências, como foi feito
demandas/               pedidos com especificação, evidência e entrega
.agents/skills/         procedimentos reutilizáveis
```

## Como foi feito

Escrito com apoio de IA generativa, sob minha direção. A divisão do trabalho e o que está ou não verificado: [`docs/como-foi-feito.md`](docs/como-foi-feito.md). O que mudou ao longo do tempo: [`docs/historico.md`](docs/historico.md). Por que cada trava existe: [`docs/decisoes.md`](docs/decisoes.md).
