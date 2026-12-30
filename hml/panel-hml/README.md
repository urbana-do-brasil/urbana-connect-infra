# Host do painel em homologação

A entrega prepara a configuração versionada do host HTTPS do painel e do
gateway interno que encaminha somente as rotas permitidas entre o painel
legado, a interface nova e o Connect de homologação. Nenhuma alteração foi feita em DNS, VPS, Caddy persistente,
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
  encaminha somente:
  - `/painel` e `/painel/` (`GET`/`HEAD`) com `302` para
    `https://<PANEL_HOST>/login`, preservando a consulta, sem alcançar
    upstream e sem emitir cookie;
  - páginas da interface nova (`/`, `/login`, `/primeiro-acesso`,
    `/atendimento`, `/equipe`, `/senha`, `/painel/decors`,
    `/_next/static/*`, `/urbana/*`, `/favicon.ico`, `/icon.png`,
    `/apple-icon.png`, `GET`/`HEAD`) para `operator-ui:3000` na rede interna
    `asaas_delivery`;
  - `/api/panel/*` (`GET`/`HEAD`/`POST`/`DELETE`) para `operator-ui:3000`,
    que aplica a própria allowlist de sessão, contas e conversas e encaminha
    ao Connect pela rede interna; o gateway não expõe `/api/operator/*`;
  - revisão, links profundos e estáticos do painel legado (`GET`/`HEAD`
    `/painel/revisao`, `/painel/revisao/*`, `/assets/*`) para `panel:8080`,
    removendo `Cookie`, `Authorization`, `Origin`, `Referer` e
    `Proxy-Authorization`;
  - API da arquiteta (`GET`/`POST` `/api/briefing/architect/*`, incluindo
    revisão, arquivos, entrega e fila de agendamento) para `panel:8080`,
    preservando o cabeçalho `Authorization` e removendo `Cookie`, `Origin`,
    `Referer` e `X-Forwarded-For`/`X-Real-IP`, como no receptor existente;
  - qualquer outra rota ou método responde `404` JSON `not_found`, sem
    alcançar upstream;
  - todas as respostas recebem `Cache-Control: private, no-store`,
    `X-Urbana-Environment: homologation`, `X-Robots-Tag: noindex, nofollow,
    noarchive`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options:
    nosniff` e `X-Frame-Options: DENY`; o `Server` é removido;
  - se a API do Connect cair, a interface responde `503` JSON
    `{"error":"operator_unavailable"}`, sem `Set-Cookie` ou redirecionamento,
    enquanto `/login` continua `200`; ao retomar, o login volta a funcionar.
    Se o gateway cair, a borda responde `502` JSON
    `{"error":"panel_gateway_unavailable","environment":"homologation"}`;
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
  `painel.urbanadobrasil.com` quando `PANEL_HOST` não está definido). A I04
  concluiu a transição: `OPERATOR_PANEL_ENABLED=false`,
  `HERMES_POC_ENABLED=false`, `OPERATOR_PANEL_API_TOKEN` vazio e conciliação
  legada default-off; não há token comum ativo.
- `hml/asaas/Caddyfile.asaas`: receptor existente preserva webhooks
  (`/api/webhook`, `/api/payments/asaas/webhook`), páginas da cliente,
  `/painel/revisao` com links profundos, `/assets/*` e
  `/api/briefing/architect/*`. A entrada antiga exata `/painel` e `/painel/`
  (`GET`/`HEAD`) recebe redirecionamento temporário `302` ao novo host,
  preservando caminho e consulta; todo `/api/operator/*` e qualquer outra rota
  continuam em `404`, para não expor API pelo host público nem permitir dois
  painéis escritores simultâneos. O receptor recebe `PANEL_HOST` no Compose.
  Respostas de revisão recebem `Cache-Control: private, no-store`.
- `hml/operate.yml`: copia `Caddyfile.panel-gateway` para o diretório da stack,
  calcula o digest de configuração (`HML_PANEL_GATEWAY_CONFIG_SHA256`) para
  recriar o gateway quando o arquivo mudar e inclui `panel-gateway` entre os
  serviços esperados do projeto Asaas.
- `hml/stack.env.example`: documenta `PANEL_HOST=painel.urbanadobrasil.com` e
  a variável opcional `PANEL_GATEWAY_IMAGE`; o DNS ainda depende de janela
  autorizada. `panel.env.example` é o modelo privado, sem valor preenchido,
  para o Caddy compartilhado (`PANEL_HOST`).
- `rehearse.py`: validação local reproduzível.

### Rotas da interface e isolamento de `/api/operator`

O gateway não encaminha mais `/api/operator/*`: qualquer chamada direta a esse
namespace no host do painel recebe `404` sem alcançar o Connect. A interface
nova recebe apenas páginas e `/api/panel/*`; seus route handlers aplicam a
allowlist de sessão, contas e conversas e encaminham ao Connect pela rede
interna, preservando `Cookie`, `Origin`, `Idempotency-Key`, `Content-Type` e
consulta. Caminhos desconhecidos, métodos errados e a API administrativa
continuam negados com `404`, tanto no gateway quanto na própria interface.

### Sessão, cache e ambiente

O login (`/login`, `200` em `operator-ui`) e a saída ocorrem no mesmo host
HTTPS. O Connect valida o cabeçalho `Origin` exatamente igual a
`OPERATOR_IDENTITY_ORIGIN`; o gateway apenas o preserva. O cookie
`__Host-urbana-operator` é emitido sem `Domain`, com `Path=/`, `Secure`,
`HttpOnly` e `SameSite=Strict`; nem o gateway nem a interface o enviam ao
painel legado ou à API da arquiteta. O isolamento por ambiente depende de cada
ambiente usar seu próprio `PANEL_HOST`, `PANEL_HOST` no Caddy e cookies
`__Host-` (host-only); a origem estrangeira é rejeitada e a borda não resolve
os nomes internos da entrega. Todas as respostas do host do painel, inclusive
erros, usam `Cache-Control: private, no-store` e
`X-Urbana-Environment: homologation`. O JSON de erro do gateway também informa
`homologation`.

### Isolamento de redes e escritores

O painel legado, a interface nova (`operator-ui`) e a API ficam somente na
rede interna `asaas_delivery` (MongoDB continua só em `data_isolated`). O
gateway fica em `asaas_delivery` e `asaas_webhook_edge`; a borda persistente
fica apenas em sua rede externa e em `asaas_webhook_edge`, sem rota para
`asaas_delivery`. O receptor existente permanece em `asaas_webhook_edge` e
`asaas_delivery` para páginas da cliente, webhooks e revisão da arquiteta.

Como `/api/operator/*` foi retirado do receptor do host público, apenas o host
do painel, pelo gateway, encaminha operações do operador. A I04 suspendeu as
escritas antigas, redireciona apenas a entrada exata `/painel`, desabilitou o
token comum e a simulação e documenta a conciliação default-off e a reversão em
`hml/operator-cutover/README.md`. Não aplique o bloco do novo host com o painel
antigo acessível por outro domínio.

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
`PANEL_HOST` sobrescrito) em ambiente isolado, sem herdar segredos do shell, e
sobe containers efêmeros com API, painel legado, `operator-ui`, site público,
receptor existente, gateway e borda Caddy simulados. Ele verifica:

- site público sem API/privado; host `app-hml` com revisão, links profundos,
  recursos estáticos, credencial da arquiteta, entrega, webhooks e páginas da
  cliente preservados, mas sem `/painel` do operador nem `/api/operator/*` ou
  `/api/panel/*`;
- `/painel` e `/painel/` no host do painel recebem `302` com `Location` exato
  para `/login` preservando consulta; `/login` responde `200` no
  `operator-ui` separado e as páginas permitidas da interface nova são
  servidas pelo mesmo upstream;
- login/saída HTTPS em `/api/panel/session` na mesma origem, `Origin`
  estrangeiro ou HTTP negado, cookie `__Host-urbana-operator` sem `Domain` com
  atributos seguros e limpeza na saída, sessão invisível ao painel legado e à
  API da arquiteta;
- rotas `/api/panel/*` encaminhadas ao `operator-ui` com consulta, `Origin`,
  cookie, `Idempotency-Key` e `X-Forwarded-Proto: https`; `/api/operator/*`,
  rotas desconhecidas, métodos errados e outras APIs negados com `404`;
- `Cache-Control: private, no-store`, `X-Urbana-Environment: homologation`,
  cabeçalhos de segurança e ausência de `Set-Cookie` em falhas;
- API parada: `/api/panel/session` responde `503` explícito
  `operator_unavailable` sem `Set-Cookie`, enquanto `/painel` continua `302` e
  `/login` continua `200`; retomada restaura o login. Gateway parado: borda
  responde `502` explícito sem troca de destino;
- redes internas, ausência de portas publicadas nos serviços internos, borda
  só no loopback, borda sem resolver ou alcançar a API interna e gateway
  alcançando `panel`/`operator-ui`/`urbana-connect`;
- remoção dos containers, redes e volumes efêmeros ao final.

## Resultados do ensaio local

Execução original de 23/12/2026 no worktree da I03 e reexecução de 24/12/2026
no worktree da I04 após a troca do operador, sem dados pessoais ou segredos:

- Docker Engine `29.9.2`, Docker Compose `v5.6.1`.
- Caddy local validado: `v2.11.4`
  (`caddy@sha256:6aeddd44c3078b0f9a35206472a11420648a79c184603ef95957d0a20044cb2b`).
- `rehearse.py`: **131 verificações PASS**, código de saída `0`, cobrindo
  validação de Caddy/Compose, HTTPS, allowlist (incluindo
  `messages/reconcile` e `release`), bloqueios, redirecionamento exato de
  `/painel`, flag desligada/sem token comum, cache/ambiente, falha explícita,
  host estranho, sonda local e isolamento de redes (reexecutado em 24/12/2026
  após a I04).
- Regressões executadas sem dados reais: `hml/site-recovery/rehearse.py`
  (rotas legadas do receptor preservadas, código `0`),
  `hml/site-preview/rehearse.py` com as imagens locais do S01/I02 (código
  `0`, configuração Compose existente válida) e `hml/asaas/test_finance.py`
  passou. O ensaio da troca do operador está em `hml/operator-cutover/`.
- Logs completos guardados fora do repositório em
  `.local/execucao-urbana-v1/evidencias-i04/ensaio-panel-hml.log`,
  `ensaio-site-recovery.log` e `ensaio-site-preview.log`.

Reexecução de 30/12/2026 no contrato atual de `/painel` e `operator-ui`, com
ambiente de shell contendo variáveis fictícias (`URBANA_FINANCE_TOKEN`,
`HERMES_CHANNEL_ENABLED=false`, `HERMES_POC_ENABLED=true`) e sem vazamento
delas na saída: **163 verificações PASS**, código de saída `0`. Os containers
`operator-ui` e API são isolados na rede `asaas_delivery`; a borda só resolve o
gateway e o gateway alcança os upstreams internos.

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
6. Na janela real da I04, suspender escritas antigas, conciliar a fila,
   redirecionar a entrada legada `/painel`, retirar
   `OPERATOR_PANEL_ENABLED`/token comum e confirmar que existe um único
   escritor. O roteiro e o ensaio local reproduzível estão em
   `hml/operator-cutover/README.md`. Em caso de falha de autorização ou
   destino errado, restaurar o Caddyfile e a stack anteriores imediatamente.

## Limites da validação

O ensaio comprova a configuração versionada e o comportamento das peças locais
com dados e destinos fictícios. Ele **não** comprova DNS, certificado público,
capacidade da VPS, o Caddy persistente, o Connect real, a imagem publicada do
painel nem o acesso externo. Esses pontos dependem dos pré-requisitos acima e
de uma janela autorizada.
