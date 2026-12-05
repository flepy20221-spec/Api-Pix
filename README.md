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
| `GET`  | `/pix/history` | Histórico de transações |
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
4. O Railway detecta automaticamente o `railway.toml` e faz o build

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

## Exemplo de uso

```bash
# Pagar R$ 10,00 por CPF
curl -X POST https://sua-api.railway.app/pix/key \
  -H "Content-Type: application/json" \
  -d '{"key_type": "CPF", "key_value": "55537568802", "amount": "10.00"}'

# Verificar status dos tokens
curl https://sua-api.railway.app/status
```

### Resposta do pagamento

Os endpoints `POST /pix/key` e `POST /pix/contact` retornam somente os dados úteis
da operação. O conteúdo interno do provedor, como banners e configurações de tela,
não é exposto.

```json
{
  "success": true,
  "message": "Pix realizado com sucesso.",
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

Os endpoints `/pix/*` e `/status*` exigem `Authorization: Bearer <PIX_API_TOKEN>`. Configure o mesmo valor forte e aleatório em `PIX_API_TOKEN` nos serviços Railway da API PIX e do Painel Admin. A API falha fechada (HTTP 503) se a variável da API estiver ausente; chamadas sem token válido são rejeitadas. `/health` permanece público para health checks.

Configure também `PIX_HMAC_SECRET` e `PIN_CODE` somente como variáveis privadas do serviço. Não use segredos que já tenham aparecido no repositório ou em seu histórico; revogue e substitua credenciais expostas.
