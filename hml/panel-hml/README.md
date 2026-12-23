# Host do painel em homologação

A entrega prepara a configuração versionada do host HTTPS do painel e do
gateway interno que encaminha somente as operações permitidas ao Connect de
homologação. Nenhuma alteração foi feita em DNS, VPS, Caddy persistente,
proxy compartilhado ou serviços reais. O ensaio local usa Docker, hosts
`.test`, CA interna do Caddy e upstreams simulados.

## Arquitetura e arquivos

- `Caddyfile.panel`: bloco para incluir no Caddy compartilhado. O bloco usa
  `PANEL_HOST` (arquivo privado `caddy-panel.env`), termina HTTPS, aplica
  cabeçalhos privados/de segurança e encaminha **tudo** ao serviço interno
  `panel-gateway:8080` na rede de borda interna do projeto de homologação. Não
  aponta para a API, MongoDB, receptor público ou outro ambiente. Se o gateway
  estiver fora, responde `502` explícito em JSON, sem destino alternativo.
- `hml/asaas/Caddyfile.panel-gateway`: gateway interno do projeto de
  homologação. Verifica que o cabeçalho `Host` é exatamente `PANEL_HOST` e
  aplica a lista permitida de rotas:
  - estáticos do painel (`GET`/`HEAD` `/painel`, `/painel/`, `/painel/*`,
    `/assets/*`) para `panel:8080`, removendo `Cookie`, `Authorization`,
    `Origin`, `Referer` e `Proxy-Authorization`;
  - API da arquiteta (`GET`/`POST` `/api/briefing/architect/*`, incluindo
    revisão, arquivos, entrega e fila de agendamento) para `panel:8080`,
    preservando o cabeçalho `Authorization` e removendo `Cookie`, `Origin`,
    `Referer` e `X-Forwarded-For`/`X-Real-IP`, como no receptor existente;
  - lista explícita de `/api/operator` para `urbana-connect:8081` na rede
    interna `asaas_delivery`, preservando `Cookie`, `Origin`, `Authorization`,
    `Idempotency-Key`, `Content-Type` e consulta; fixa
    `X-Forwarded-Proto: https` e `Host: urbana-connect`;
  - qualquer outra rota ou método responde `404` JSON `not_found`, sem
    alcançar API ou painel;
  - todas as respostas recebem `Cache-Control: private, no-store`,
    `X-Urbana-Environment: homologation`, `X-Robots-Tag: noindex, nofollow,
    noarchive`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options:
    nosniff` e `X-Frame-Options: DENY`; o `Server` é removido;
  - quando a API para ou recusa conexão, responde `502` JSON
    `{"error":"upstream_unavailable","environment":"homologation"}`, sem
    `Set-Cookie`, sem redirecionamento e sem troca de destino. Quando retoma,
    a mesma origem volta a atender;
  - sonda local `http://127.0.0.1:8082/__gateway/health` usada pelo
    healthcheck do Compose; não escuta outra interface.
- `hml/asaas/compose.asaas.yaml`: adiciona o serviço `panel-gateway` com
  imagem Caddy fixada por digest (`PANEL_GATEWAY_IMAGE` opcional; padrão
  `caddy:2.11.4-alpine@sha256:6aeddd44c3078b0f9a35206472a11420648a79c184603ef95957d0a20044cb2b`),
  limites de CPU/memória, sem portas publicadas, nas redes internas
  `asaas_delivery` e `asaas_webhook_edge`, com rótulo
  `br.com.urbana.environment=homologation` e `PANEL_HOST`. O serviço `panel`
  fica somente na rede interna `asaas_delivery` (não é mais alcançável direto
  pela borda). A API passa a receber `OPERATOR_IDENTITY_ENABLED=true`,
  `OPERATOR_IDENTITY_ORIGIN=https://${PANEL_HOST}` e
  `OPERATOR_PANEL_BASE_URL=https://${PANEL_HOST}` (padrão
  `painel.urbanadobrasil.com` quando `PANEL_HOST` não está definido). O token
  legado e `OPERATOR_PANEL_ENABLED=true` permanecem temporariamente para a
  transição da I04; a retirada faz parte dessa migração.
- `hml/asaas/Caddyfile.asaas`: receptor existente preserva webhooks
  (`/api/webhook`, `/api/payments/asaas/webhook`), páginas da cliente,
  `/painel/revisao` com links profundos, `/assets/*` e
  `/api/briefing/architect/*`. O painel do operador (`/painel`) e todo
  `/api/operator/*` deixam de existir nesse host público e caem em `404`, para
  não expor API pelo host público nem permitir dois painéis escritores
  simultâneos. Respostas de revisão recebem `Cache-Control: private, no-store`.
- `hml/operate.yml`: copia `Caddyfile.panel-gateway` para o diretório da stack,
  calcula o digest de configuração (`HML_PANEL_GATEWAY_CONFIG_SHA256`) para
  recriar o gateway quando o arquivo mudar e inclui `panel-gateway` entre os
  serviços esperados do projeto Asaas.
- `hml/stack.env.example`: documenta `PANEL_HOST=painel.urbanadobrasil.com` e
  a variável opcional `PANEL_GATEWAY_IMAGE`; o DNS ainda depende de janela
  autorizada. `panel.env.example` é o modelo privado, sem valor preenchido,
  para o Caddy compartilhado (`PANEL_HOST`).
- `rehearse.py`: validação local reproduzível.

### Lista exata permitida em `/api/operator`

| Método | Caminho | Uso |
|---|---|---|
| `POST`, `GET`, `DELETE` | `/api/operator/session` | login, sessão atual e saída |
| `POST` | `/api/operator/session/activity` | renovação explícita de atividade |
| `POST` | `/api/operator/session/first-access` | primeiro acesso com código |
| `POST` | `/api/operator/session/password` | troca de senha |
| `GET`, `POST` | `/api/operator/accounts` | listar e criar atendentes |
| `GET` | `/api/operator/accounts/{id}` | consultar conta |
| `POST` | `/api/operator/accounts/{id}/access-reset` | emitir novo código |
| `POST` | `/api/operator/accounts/{id}/deactivate` | desativar atendente |
| `POST` | `/api/operator/accounts/{id}/reactivate` | reativar atendente |
| `GET` | `/api/operator/conversations` | fila humana |
| `GET` | `/api/operator/conversations/{contactId}` | histórico e contexto |
| `POST` | `/api/operator/conversations/{contactId}/assume` | assumir conversa |
| `POST` | `/api/operator/conversations/{contactId}/messages` | responder |
| `POST` | `/api/operator/conversations/{contactId}/messages/reconcile` | conciliação explícita de envio incerto (C05) |
| `POST` | `/api/operator/conversations/{contactId}/ownership/urba` | devolver à Urba |
| `POST` | `/api/operator/conversations/{contactId}/release` | liberação individual de conversa pela CEO (C07) |

`{id}` e `{contactId}` aceitam um único segmento
`[A-Za-z0-9._:-]{1,160}` (inclusive `%3A` codificado na URL, como
`poc%3Aana`). Qualquer outro caminho, segmento extra, método ou namespace de
API é negado com `404`. Rotas futuras exigem alteração explícita neste arquivo
e revisão de segurança.

### Sessão, cache e ambiente

O login e a saída ocorrem no mesmo host HTTPS. O Connect valida o cabeçalho
`Origin` exatamente igual a `OPERATOR_IDENTITY_ORIGIN`; o gateway apenas o
preserva. O cookie `__Host-urbana-operator` é emitido pelo Connect sem
`Domain`, com `Path=/`, `Secure`, `HttpOnly` e `SameSite=Strict`; o gateway não
o envia ao painel estático nem à API da arquiteta. O isolamento por ambiente
depende de cada ambiente usar seu próprio `PANEL_HOST`, `PANEL_HOST` no Caddy
e cookies `__Host-` (host-only); a origem estrangeira é rejeitada e a borda
não resolve os nomes internos da entrega. Todas as respostas do host do
painel, inclusive erros, usam `Cache-Control: private, no-store` e
`X-Urbana-Environment: homologation`. O JSON de erro também informa
`homologation`.

### Isolamento de redes e escritores

O painel e a API ficam somente na rede interna `asaas_delivery` (MongoDB
continua só em `data_isolated`). O gateway fica em `asaas_delivery` e
`asaas_webhook_edge`; a borda persistente fica apenas em sua rede externa e
em `asaas_webhook_edge`, sem rota para `asaas_delivery`. O receptor existente
permanece em `asaas_webhook_edge` e `asaas_delivery` para páginas da cliente,
webhooks e revisão da arquiteta.

Como `/painel` e `/api/operator/*` foram retirados do receptor do host
público, apenas o host do painel, pelo gateway, encaminha operações do
operador. O token comum legado ainda existe na API para não quebrar o ensaio de
transição; a I04 deve suspender escritas antigas, conciliar a fila, redirecionar
a entrada antiga e desabilitar o token. Não aplique o bloco do novo host com o
painel antigo acessível por outro domínio.

## Como reproduzir o ensaio local

Pré-requisitos: Python 3, Docker Engine com contexto local por socket Unix
(`DOCKER_HOST` desmarcado) e a imagem oficial do Caddy já presente no cache
local. O ensaio não puxa imagens, não altera `/etc/hosts`, DNS, VPS ou
serviços reais; usa nomes `.test` e credenciais aleatórias temporárias, sem
imprimi-las.

```bash
python3 hml/panel-hml/rehearse.py \
  --local-caddy-image caddy:2.11.4-alpine
```

O ensaio valida os arquivos de exemplo, `caddy validate` do gateway, do
receptor existente, dos blocos do hostinger e da borda do painel, o
`docker compose config` do projeto base e do projeto Asaas (inclusive com
`PANEL_HOST` sobrescrito), e sobe containers efêmeros com API, painel, site
público, receptor existente, gateway e borda Caddy simulados. Ele verifica:

- site público sem API/privado; host `app-hml` com revisão, links profundos,
  recursos estáticos, credencial da arquiteta, entrega, webhooks e páginas da
  cliente preservados, mas sem `/painel` do operador nem `/api/operator/*`;
- login/saída HTTPS na mesma origem, `Origin` estrangeiro ou HTTP negado,
  cookie `__Host-urbana-operator` sem `Domain` com atributos seguros e limpeza
  na saída, sessão invisível ao painel estático e à API da arquiteta;
- todas as rotas permitidas da tabela acima encaminhadas com consulta,
  `Origin`, cookie, `Idempotency-Key` e `X-Forwarded-Proto: https`; rotas
  desconhecidas, métodos errados e outras APIs negados com `404`;
- `Cache-Control: private, no-store`, `X-Urbana-Environment: homologation`,
  cabeçalhos de segurança e ausência de `Set-Cookie` em falhas;
- erro `502` explícito ao parar a API (e ao parar o gateway), painel estático
  ainda servido com a API parada, retorno do login na mesma origem depois de
  retomar, sem troca de destino;
- redes internas, ausência de portas publicadas nos serviços internos, borda
  só no loopback, borda sem resolver ou alcançar a API interna e gateway
  alcançando `panel`/`urbana-connect`;
- remoção dos containers, redes e volumes efêmeros ao final.

## Resultados do ensaio local

Execução de 23/12/2026 no worktree da I03, sem dados pessoais ou segredos:

- Docker Engine `29.9.2`, Docker Compose `v5.6.1`.
- Caddy local validado: `v2.11.4`
  (`caddy@sha256:6aeddd44c3078b0f9a35206472a11420648a79c184603ef95957d0a20044cb2b`).
- `rehearse.py`: **128 verificações PASS**, código de saída `0`, cobrindo
  validação de Caddy/Compose, HTTPS, allowlist (incluindo
  `messages/reconcile` e `release`), bloqueios, cache/ambiente, falha
  explícita, host estranho, sonda local e isolamento de redes.
- Regressões executadas sem dados reais: `hml/site-recovery/rehearse.py`
  (rotas legadas do receptor preservadas, código `0`) e
  `hml/site-preview/rehearse.py` com as imagens locais do S01/I02 (código
  `0`, configuração Compose existente válida). `hml/asaas/test_finance.py`
  passou.
- Logs completos guardados fora do repositório em
  `.local/execucao-urbana-v1/evidencias-i03/ensaio.log`,
  `regressao-site-recovery.log` e `regressao-site-preview.log`.

## Pré-requisitos operacionais ainda pendentes

Nada abaixo foi feito nesta entrega; são condições para a ativação real:

1. Criar e confirmar o DNS de `painel.urbanadobrasil.com` (NXDOMAIN no
   inventário da I01) e emitir/validar o certificado público no Caddy
   compartilhado.
2. Confirmar acesso e capacidade da VPS compartilhada; reservar janela
   autorizada e guardar cópia do Caddyfile persistente anterior e do arquivo
   de ambiente da stack antes de alterar.
3. Publicar a imagem do painel e a imagem da API com os contratos de sessão
   (C01/C02/C03 e interface S05/S06) fixadas por digest imutável; o Compose
   exige `PAINEL_IMAGE` por digest e as flags de identidade usam
   `https://${PANEL_HOST}` conforme `PANEL_HOST` definido na stack.
4. Preencher fora do Git os arquivos privados `stack.env` (`PANEL_HOST`,
   `PANEL_GATEWAY_IMAGE` opcional, imagem/tokens já existentes) e
   `caddy-panel.env` (`PANEL_HOST` igual). Aplicar o overlay Asaas, validar o
   Compose e o Caddy completo, conectar o Caddy persistente à rede
   `urbana-connect-hml-asaas_asaas_webhook_edge` preservando a conexão
   existente e recarregar.
5. Criar a primeira conta CEO pelo procedimento restrito de bootstrap da C01,
   com senha em arquivo privado fora do Git; não versionar senha, token ou
   cookie. Validar login, saída, falha da API, revisão da arquiteta, arquivos,
   links profundos e receptor de fora da VPS com dados sintéticos.
6. Na janela da I04, suspender escritas antigas, conciliar a fila, redirecionar
   a entrada legada `/painel`, retirar `OPERATOR_PANEL_ENABLED`/token comum e
   confirmar que existe um único escritor. Em caso de falha de autorização ou
   destino errado, restaurar o Caddyfile e a stack anteriores imediatamente.

## Limites da validação

O ensaio comprova a configuração versionada e o comportamento das peças locais
com dados e destinos fictícios. Ele **não** comprova DNS, certificado público,
capacidade da VPS, o Caddy persistente, o Connect real, a imagem publicada do
painel nem o acesso externo. Esses pontos dependem dos pré-requisitos acima e
de uma janela autorizada.
