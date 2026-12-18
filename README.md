# RecargaPay PIX API

API de automação de pagamentos PIX via RecargaPay, construída com **FastAPI** e pronta para deploy no **Railway**.

## Endpoints

| Método | Rota | Descrição |
|--------|------|-----------|
| `GET`  | `/` | Boas-vindas e mapa de endpoints |
| `GET`  | `/health` | Health check (Railway) |
| `GET`  | `/status` | Status de todos os tokens |
| `POST` | `/status/renew` | Renovar Bearer Token manualmente |
| `POST` | `/pix/key` | Pagar PIX por chave (CPF/CNPJ/PHONE/EMAIL/EVP) |
| `POST` | `/pix/contact` | Pagar PIX por contato recente |
| `GET`  | `/pix/history` | Histórico persistente do cliente autenticado |
| `POST` | `/pix/payment-review` | Conferir uma compra CashPix existente |
| `GET`  | `/pix/contacts` | Listar contatos recentes |
| `GET`  | `/pix/keys` | Listar chaves PIX da conta |
| `GET`  | `/pix/balance` | Consultar saldo da carteira |
| `POST` | `/pix/lookup` | Consultar destinatário sem pagar |
| `GET`  | `/pix/integrity-hash` | Gerar integrityHash para uma chave |
| `GET`  | `/docs` | Swagger UI (documentação interativa) |
| `GET`  | `/redoc` | ReDoc |

## Deploy no Railway

1. Acesse [railway.app](https://railway.app) e crie um novo projeto
2. Selecione **"Deploy from GitHub repo"** e escolha este repositório
3. Em **Settings > Variables**, adicione as variáveis do `.env.example`
4. Anexe um [volume persistente](https://docs.railway.com/volumes) ao serviço, por exemplo em `/data`. Use uma única instância com acesso ao mesmo arquivo SQLite.
5. Confira a configuração do diário e os identificadores enviados pelos clientes antes de habilitar pagamentos.

### Atualização de uma instalação existente

Pause o envio de pagamentos e aguarde as compras em andamento terminarem.
Antes de trocar o contêiner, preserve uma cópia consistente do diário anterior.
Na configuração antiga, o arquivo padrão era `/tmp/cashpix-review.sqlite3`.
Se houver registros, copie o banco para o volume com o serviço sem gravações,
preserve o original e verifique as tentativas pendentes antes de retomar o tráfego.
O código lê a tabela anterior `cashpix_purchases` para revisão e bloqueio de
duplicatas. O histórico antigo que existia apenas em memória não pode ser recuperado
desse arquivo. Se o diário foi perdido, confira os saques diretamente com o provedor
antes de liberar novas tentativas.

Em Railway, a aplicação usa `RAILWAY_VOLUME_MOUNT_PATH/cashpix-review.sqlite3`.
Um caminho definido em `CASHPIX_REVIEW_JOURNAL_PATH` precisa estar no volume.
Sem o volume, o serviço recusa pagamentos com HTTP 503. O endpoint `/health`
indica que o processo está ativo. Teste também `GET /pix/history` com autenticação
para verificar o diário. Fora do Railway, o padrão é
`~/.api-pix/cashpix-review.sqlite3`. Restrinja o acesso ao banco e aos backups,
pois o histórico contém dados dos destinatários. Não apague registros para
liberar uma operação incerta.

## Variáveis de Ambiente Obrigatórias

| Variável | Descrição |
|----------|-----------|
| `GOOGLE_CLIENT_ID` | Client ID OAuth do aplicativo, correspondente ao refresh token |
| `GOOGLE_REFRESH_TOKEN` | Refresh token Google OAuth2 usado para renovar a sessão |
| `LOGIN_CPF` | CPF da conta, no formato usado pelo Python |
| `PIN_CODE` | PIN de segurança da conta |

Configure também os identificadores da conta/dispositivo e os segredos do serviço
indicados no `.env.example`, com os mesmos valores da sessão do Python.
O único token de sessão configurado é `GOOGLE_REFRESH_TOKEN`. O bearer, o refresh
RecargaPay retornado no login e a validade são gerados e guardados em memória.
Não configure `BEARER_TOKEN`, `RECARGA_REFRESH_TOKEN` ou `BEARER_EXPIRES` no Railway:
esses valores antigos são ignorados pelo código.

O proxy de autenticação usa `RECARGA_PROXY_HOST`, `RECARGA_PROXY_PORT`,
`RECARGA_PROXY_USERNAME` e `RECARGA_PROXY_PASSWORD`. Ele é aplicado às chamadas da
RecargaPay, incluindo login, saldo e operações PIX. O refresh Google usa conexão
direta. Não configure `HTTPS_PROXY` global para esse fluxo.

## Envio e conferência de pagamentos

As duas rotas de pagamento exigem `amount` como texto, positivo, em reais, com
até oito dígitos inteiros e até duas casas decimais. A API converte `"10"` e
`"10.0"` em `"10.00"`. Um valor ausente, zero, negativo ou com frações de
centavo recebe HTTP 422 antes da criação do carrinho.

Gere e salve um UUID por tentativa no cliente **antes** de chamar a API. Use-o
em `Idempotency-Key` e reutilize-o se houver reenvio. Na ausência desse cabeçalho,
a API usa `X-Request-ID` e, como último recurso para CashPix, o UUID do saque.
Não dependa de IDs gerados por proxies. Um novo identificador para a mesma
operação pode gerar outro Pix se não houver um saque vinculado.

Para CashPix envie também o UUID do saque em `X-CashPix-Withdrawal-ID`.
Uma reserva bloqueia outras tentativas desse saque enquanto ele estiver em
preparação, em processamento, com resultado incerto ou aprovado. Guarde o UUID
da tentativa para a revisão. Outros clientes usam somente o identificador da
tentativa e consultam seu próprio histórico.

| Resultado | Ação do cliente |
|---|---|
| `success=true` e `completed` | Registrar a confirmação. A API exige conclusão, status de sucesso, referência do Pix e pedido ou comprovante válido. |
| HTTP 409 | A tentativa ou o saque já está registrado. Confira a operação existente. |
| `uncertain=true`, `pending_authentication`, timeout ou resposta ausente | Suspender o reenvio e conferir a operação com o provedor. |
| Falha de preparação com `retry_safe=true` | Corrigir a causa e reutilizar a tentativa. A compra ainda não foi enviada. |
| Recusa final com `failed` e `retry_safe=true` | Uma nova tentativa autorizada exige outro UUID e mantém o mesmo UUID do saque. |

`GET /pix/history?limit=50&offset=0` lista até 500 itens por página. Cada `id`
é o UUID da tentativa. O histórico mantém o estado `aprovado` para pagamentos
concluídos. O diário nunca grava o PIN nem os tokens do provedor.

Para conferir uma compra CashPix, envie `attempt_id`, `withdrawal_id` e
`amount` a `POST /pix/payment-review`. A rota consulta o provedor sem executar
outra compra. Só use a decisão quando `authoritative=true`. Se a compra não
retornou um identificador de execução, a conferência automática pode ser
impossível. Nesse caso, faça a conciliação com o provedor antes de tomar
qualquer decisão sobre o saldo.

## Exemplos

As chamadas abaixo apenas consultam informações. Defina `API_URL` e
`PIX_API_TOKEN` no ambiente local.

```bash
curl -H "Authorization: Bearer $PIX_API_TOKEN" "$API_URL/status"
curl -H "Authorization: Bearer $PIX_API_TOKEN" "$API_URL/pix/history?limit=10"
```

Exemplo de corpo de `POST /pix/key` com uma chave fictícia. Use os cabeçalhos
`Authorization: Bearer <token>`, `Content-Type: application/json` e
`Idempotency-Key: <UUID da tentativa>`. Esta rota inicia uma transferência.

```json
{"key_type": "EMAIL", "key_value": "exemplo@example.org", "amount": "10.00"}
```

## Testes locais

Em um ambiente virtual sem credenciais de produção, execute

```bash
python -m pip install -r requirements-test.txt
python -m unittest discover -s tests -v
```

Os testes de pagamento usam um diário temporário e simulam o provedor.
Incluem concorrência, perda da resposta após o envio, revisão e reinício.

### Resposta do pagamento

Os endpoints `POST /pix/key` e `POST /pix/contact` retornam somente os dados úteis
da operação. O conteúdo interno do provedor, como banners e configurações de tela,
não é exposto.

```json
{
  "success": true,
  "message": "Pix realizado com sucesso.",
  "retry_safe": false,
  "uncertain": false,
  "transaction": {
    "status": "completed",
    "amount": {
      "value": "0.01",
      "currency": "BRL",
      "formatted": "R$ 0,01"
    },
    "payment_method": "WALLET",
    "receipt_url": "https://recargapay.com.br/user/history/1234567890/voucher",
    "created_at": "2026-09-12T17:11:51.687948",
    "references": {
      "pix_id": "pix-exemplo",
      "cart_id": "cart-exemplo",
      "run_id": "run-exemplo",
      "order_id": 1234567890
    }
  },
  "receiver": {
    "name": "Cliente Exemplo",
    "document": "***.456.789-**",
    "key": "12345678909",
    "key_type": "CPF",
    "institution": {
      "name": "PICPAY",
      "ispb": "22896431",
      "branch": "***",
      "account_number": "*****"
    }
  }
}
```

### Resposta do saldo

As contas internas com saldo e bloqueio zerados são removidas automaticamente.

```json
{
  "success": true,
  "message": "Saldo consultado com sucesso.",
  "wallet_available": true,
  "balance": {
    "available": 0.09,
    "blocked": 0.0,
    "available_for_discounts": 0.09,
    "currency": "BRL",
    "formatted_available": "R$ 0,09",
    "formatted_blocked": "R$ 0,00"
  },
  "sources": [
    {
      "id": "user-cashin-pix",
      "amount": 0.09,
      "blocked": 0.0,
      "formatted_amount": "R$ 0,09",
      "tags": ["available"]
    }
  ]
}
```

### Resposta da consulta de chave

```json
{
  "success": true,
  "found": true,
  "message": "Chave Pix encontrada.",
  "pix_id": "pix-exemplo",
  "receiver": {
    "name": "Cliente Exemplo",
    "document": "***.456.789-**",
    "owner_type": "NATURAL_PERSON",
    "same_owner": false,
    "key": "12345678909",
    "key_type": "CPF",
    "institution": {
      "name": "BANCO EXEMPLO",
      "ispb": "12345678",
      "branch": "***",
      "account_number": "*****"
    }
  }
}
```

## Renovação Automática de Tokens

A API renova o Bearer Token automaticamente em 2 etapas:
1. **Google OAuth2**: `GOOGLE_REFRESH_TOKEN` → novo `access_token` (sem `client_secret`)
2. **RecargaPay login**: `grant_type=google_access_token`, CPF e formulário de dispositivo do Python → novo Bearer Token (~24h)

A inicialização gera a sessão e consulta o saldo em segundo plano, registrando
o resultado sem expor tokens ou valores financeiros. A sessão é reaproveitada até a expiração.
Quando o bearer está ausente ou expirado, a API gera outra sessão. Nos HTTP 401/403, consultas refazem a cadeia Google e são
repetidas uma única vez com o bearer novo. O refresh direto RecargaPay não é usado.
Um 403 HTML identificado como bloqueio CloudFront/Cloudflare é registrado sem
refazer o login: ele não é tratado como expiração do bearer.
Cada processo inicia com a sessão vazia e guarda o bearer gerado em memória para
as chamadas seguintes. `/status/renew` permite solicitar outra sessão pela mesma
cadeia Google. O login envia o bearer atual nos cabeçalhos, como o Python.
A compra que efetiva o pagamento não é repetida.
O processo atualiza o token em memória; após reiniciar, pode obter outra sessão a
partir do mesmo refresh Google, sem preencher o bearer manualmente.
O refresh Google pode ser revogado; a renovação depende de ele continuar válido e
de o provedor aceitar o login.


## Segurança do serviço

Os endpoints `/pix/*` e `/status*` exigem `Authorization: Bearer <token>`.
Configure segredos fortes e distintos para cada cliente habilitado em
`PIX_API_TOKEN` (CashPix), `COINPIX_PIX_API_TOKEN` e `PUPUIA_PIX_API_TOKEN`.
Sem nenhum token configurado, a API retorna HTTP 503 nas rotas protegidas.
O histórico e os identificadores de tentativa são separados por cliente.
A revisão de saques exige o token CashPix. A rota `/health` permanece pública.

Configure também `PIX_HMAC_SECRET` e `PIN_CODE` somente como variáveis privadas do serviço. Não use segredos que já tenham aparecido no repositório ou em seu histórico; revogue e substitua credenciais expostas.
