# Troca controlada do operador e reversão (I04 · #26)

Entrega local e reproduzível para preparar a janela de troca do painel legado
pelo painel autenticado por sessão individual do Connect. Nada nesta entrega
altera DNS, VPS, Caddy compartilhado, proxy, bot, serviços reais ou volumes;
o ensaio usa somente Docker local, nomes `.test`, CA interna do Caddy e
upstreams simulados.

## O que foi preparado

- `hml/asaas/compose.asaas.yaml`:
  - `OPERATOR_PANEL_ENABLED=false`, `OPERATOR_PANEL_API_TOKEN` vazio e
    `HERMES_POC_ENABLED=false` no host de homologação; o token comum legado não
    é mais aceito nem exigido pelo deploy.
  - `OPERATOR_IDENTITY_ENABLED=true` e `OPERATOR_IDENTITY_ORIGIN` no host do
    painel; sessão individual (CEO/atendente) é o único caminho de escrita.
  - conciliação legada default-off (`OPERATOR_LEGACY_RECONCILIATION_ENABLED=false`)
    e token próprio vazio fora da janela.
  - `asaas-webhook` recebe `PANEL_HOST` para o redirecionamento da entrada
    antiga.
- `hml/asaas/Caddyfile.asaas`: redirecionamento temporário `302` somente para
  `GET`/`HEAD` em `/painel` e `/painel/` exatos, preservando caminho e consulta
  (`https://<PANEL_HOST><uri>`). `/painel/revisao`, links profundos,
  `/assets/*`, `/api/briefing/architect/*`, webhooks, páginas da cliente e o
  receptor continuam nas rotas existentes. `/api/operator/*` e qualquer outro
  caminho no host público continuam `404`.
- `hml/operator-cutover/compose.reconcile.yaml`: overlay temporário da janela
  administrativa. Liga o endpoint interno de conciliação e exige
  `OPERATOR_LEGACY_RECONCILIATION_TOKEN` próprio (o `config` falha sem ele).
  A rota administrativa não está na allowlist do gateway e não é exposta pelo
  host do painel.
- `hml/operator-cutover/cutover.env.example`: modelo sem valores/segredos. O
  token comum retirado não deve ser reintroduzido.
- `hml/operator-cutover/registro.example.md`: modelo de registro da janela
  (tempo, revisões, digests, hashes, resultados e critérios de interrupção),
  sem dados pessoais, tokens ou cookies.
- `hml/asaas/operate.py`, `hml/asaas/test_finance.py` e `hml/operate.yml`:
  deixam de exigir `OPERATOR_PANEL_API_TOKEN`; o segredo antigo não é
  selecionado nem encaminhado ao Compose.
- `hml/operator-cutover/FixtureApi.java` e `rehearse.py`: ensaio local
  reproduzível com um upstream HTTP simulado (JDK local), `operator-ui`
  simulado separado e Caddy local. O contrato atual do gateway é exercitado:
  `/painel` e `/painel/` no host do painel redirecionam com `302` para
  `/login` (preservando consulta); `/login` responde `200` no `operator-ui`;
  páginas e `/api/panel/*` vão ao `operator-ui`, que encaminha a allowlist ao
  Connect simulado; `/api/operator/*` direto no host do painel continua `404`.

## Roteiro proposto para a janela autorizada

Este roteiro é operacional e **não foi executado em ambiente real**. Antes de
qualquer mudança, registre horário, revisão, digests das imagens, hashes dos
arquivos e guarde cópias privadas (fora do Git) do Caddyfile persistente e do
arquivo de ambiente da stack.

1. **Pré-condições**: DNS e certificado público do `PANEL_HOST` confirmados,
   imagens da API/painel/gateway publicadas por digest, CEO inicial criada
   pelo bootstrap restrito da C01 com senha em arquivo privado fora do Git e
   aceite comercial/jurídico da I05 registrado. Confirme a cópia anterior do
   Caddy e da stack.
2. **Suspender escritas antigas**: aplique a configuração versionada com
   `OPERATOR_PANEL_ENABLED=false`, `OPERATOR_PANEL_API_TOKEN` vazio e
   `HERMES_POC_ENABLED=false` (e sem o overlay de conciliação). Valide
   `docker compose config --quiet` e `caddy validate` antes de recarregar.
   Confira que escritas antigas e chamadas com o token comum são recusadas;
   nunca mantenha dois escritores ao mesmo tempo.
3. **Redirecionar a entrada antiga**: instale o bloco de
   `hml/asaas/Caddyfile.asaas` atualizado no receptor e recarregue o Caddy de
   forma validada. Confira `GET /painel` e `/painel/` exatos com `302` para o
   novo host (consulta preservada), `POST /painel` e outros caminhos em `404`,
   e revise `/painel/revisao`, links profundos, `/assets/*`, API/credencial da
   arquiteta, arquivos, receptor Meta/Asaas e páginas da cliente. No host do
   painel, confirme `GET`/`HEAD /painel` e `/painel/` com `302` para
   `https://<PANEL_HOST>/login` (consulta preservada), `/login` com `200` no
   `operator-ui` e `/api/operator/*` direto em `404`.
4. **Conferir sessão nova**: pelo host HTTPS do painel, faça login de CEO e de
   atendente pelas rotas `/api/panel/*` da interface nova, confirme cookie
   `__Host-urbana-operator` (Path `/`, Secure, HttpOnly, SameSite Strict, sem
   Domain), consulta de sessão, fila, histórico e bloqueio de origem/cookie
   inválidos. Confirme que atendente não administra contas e que a CEO não
   assume conversa de outra pessoa.
5. **Conciliar fila legada**: com o overlay `compose.reconcile.yaml` e
   `OPERATOR_LEGACY_RECONCILIATION_TOKEN` gerado só para a janela, chame o
   endpoint interno a partir da rede privada/loopback (nunca pelo gateway):
   `POST /api/operator/admin/legacy-attendance/reconcile` com bearer próprio.
   Esperado na primeira chamada `{"examined":1,"released":1,"skipped":0}` (ou
   as contagens reais observadas) e na repetição `0/0/0`, preservando
   histórico, modo `HUMAN` e versão da conversa; confira a auditoria sem
   conteúdo, e-mail ou credencial. Remova o overlay e reaplique; o endpoint
   deve voltar a ficar indisponível.
6. **Encerrar a janela**: confirme somente o novo painel autenticado escrevendo,
   token comum rejeitado, simulação desligada, revisão/receptor íntegros e
   fila reconciliada. Registre tempo, revisões, digests, hashes e resultado.

### Critérios objetivos de interrupção

Interrompa a troca, restrinja o painel e restaure a cópia anterior das rotas e
da stack (sem reativar o token comum) se ocorrer qualquer um destes eventos:

- credencial comum, cookie inválido ou escrita sem sessão válida aceita;
- `/painel` redirecionar para destino diferente do `PANEL_HOST` esperado, ou
  rota proibida responder `2xx`/alcançar upstream indevido;
- `/painel/revisao`, links profundos, `/assets/*`, API/credencial da arquiteta,
  arquivos ou receptor Meta/Asaas falharem;
- conciliação sem auditoria, com efeito repetido ou alterando modo/histórico;
- qualquer divergência de versão/digest ou falha de validação de Caddy/Compose.

### Reversão preservando dados

Guarde antes da janela a cópia do Caddyfile/receptor e da stack. Em falha,
restaure a versão e as rotas anteriores validadas mantendo os volumes e o
MongoDB; não faça `down --volumes`, não apague contas nem mensagens criadas
desde a troca e não reenvie mensagens já registradas (a idempotência concluída
deve continuar devolvendo `duplicate: true`). Em falha de autorização, mantenha
o painel restrito até validar a recuperação. Repita os testes externos e
registre o resultado.

## Ensaio local reproduzível

Pré-requisitos: Python 3, Docker Engine com contexto local por socket Unix
(`DOCKER_HOST` desmarcado), imagem oficial do Caddy no cache local e uma
imagem JDK 21 local para a fixture HTTP (padrão `eclipse-temurin:21-jdk-jammy`).
O ensaio não puxa imagens, não altera `/etc/hosts`, DNS, VPS ou serviços reais,
não usa credenciais reais e não imprime tokens/cookies.

```bash
python3 hml/operator-cutover/rehearse.py \
  --local-caddy-image caddy:2.11.4-alpine \
  --local-java-image eclipse-temurin:21-jdk-jammy \
  --report /caminho/fora/do/repo/ensaio-resultado.json
```

O ensaio valida `cutover.env.example` sem segredos, `docker compose config` do
projeto base + Asaas + overlay de conciliação (inclusive a recusa do overlay
sem token), `caddy validate` do gateway/receptor/borda e executa em Docker
efêmero (redes internas, borda TLS local só em `127.0.0.1`, hosts `.test`):

- **Antes (cenário legado simulado)**: revisão, links profundos, estáticos,
  credencial da arquiteta e receptores preservados; `/painel` legado servido e
  escrita com token comum aceita no cenário simulado, registrando o estado
  inicial sem dois escritores.
- **Depois**: o mesmo conjunto de revisão/receptor continua funcionando no host
  público e no novo host; `/painel` e `/painel/` exatos redirecionam ao host
  novo preservando consulta, e no host novo `/painel`/`/painel/` respondem
  `302` com `Location` para `/login`, onde o `operator-ui` separado responde
  `200`; `POST /painel`, `/painel/*` diferente de revisão, `/api/operator/*`
  direto e demais rotas continuam `404`, enquanto `/api/panel/*` é atendido
  pelo `operator-ui` simulado.
- **Sessão individual**: login/logout de CEO e atendente pelas rotas
  `/api/panel/*` no host novo, cookie `__Host-` seguro, recusa de origem
  estrangeira/HTTP, sessão/cookie inválidos, separação de perfil e posse (CEO
  respeita posse da atendente).
- **Bloqueios e conciliação**: token comum rejeitado no host novo e na API
  interna; simulação Hermes desligada; endpoint administrativo nunca exposto
  pelo gateway e default-off; overlay com token próprio faz a liberação
  `1/1/0`, registra auditoria sem conteúdo/segredos e repetição devolve
  `0/0/0` sem auditoria duplicada, preservando histórico/modo/versão.
- **Envio uma vez**: envio autenticado grava uma única mensagem e uma única
  chamada ao adaptador simulado; repetição da chave devolve o mesmo evento com
  `duplicate: true` sem reenviar; chave divergente gera conflito e autoria vem
  da sessão (cabeçalho forjado é ignorado).
- **Falha e reversão**: destino incorreto é injetado e detectado pelos
  critérios objetivos; em seguida as rotas anteriores são restauradas (sem
  redirecionamento novo), a API reinicia e as contas/mensagens novas, sessão,
  histórico e contadores permanecem, com repetição da chave sem reenvio e sem
  reconciliador ativo.

Os containers, redes e volumes efêmeros são removidos ao final.

## Resultados do ensaio local

Execução de 24/12/2026 no worktree da I04, sem dados pessoais nem segredos:

- Docker Engine `29.9.2`, Docker Compose `5.6.1`.
- Caddy local `v2.11.4` (`caddy@sha256:6aeddd44c3078b0f9a35206472a11420648a79c184603ef95957d0a20044cb2b`).
- Fixture JDK 21 local `eclipse-temurin@sha256:22f88be5b263ffcbe2e2d70eeea13478a6010736146194f0bfb7f68d91d5bbf1`.
- `hml/operator-cutover/rehearse.py`: **117 verificações PASS**, código `0`,
  24,6 s; estado final resumido: 3 contas, 2 mensagens, 1 chamada de envio,
  1 escrita legada do cenário anterior, 3 registros de auditoria de
  conciliação.
- Hashes SHA-256 registrados na execução:
  - `hml/asaas/Caddyfile.asaas`: `b07feb5cae1eaaffedae4ee5d344949a31d9ca9e379f361ed07e89e3bb839277`
  - `hml/asaas/Caddyfile.panel-gateway`: `088c58811bec9323dcdec829a6fa9fef47634f5ec50debfd8d0a257c6fff896d`
  - `hml/asaas/compose.asaas.yaml`: `458554232cc03b61871ea11f66937a1866cdaff3f2be1c2c8d1509a4f130c45c`
  - `hml/operator-cutover/compose.reconcile.yaml`: `428b943acaff9ec7d0bd5aea78bccd79a590b2fff1a2bd3c3bae0d97887227e8`
  - `hml/operator-cutover/FixtureApi.java`: `f4119e872959f35b7690feea754df579fce78da933baebf63119b45fb3447161`
- Regressões executadas sem dados reais, todas com código `0`:
  - `hml/panel-hml/rehearse.py`: **131 verificações PASS**;
  - `hml/site-recovery/rehearse.py`: 26 PASS;
  - `hml/site-preview/rehearse.py` (imagens locais S01/I02): 37 PASS;
  - `hml/asaas/test_finance.py`: `OK`.
- Logs e relatório guardados fora do repositório em
  `.local/execucao-urbana-v1/evidencias-i04/` (`ensaio-cutover.log`,
  `ensaio-resultado.json`, `ensaio-panel-hml.log`, `ensaio-site-recovery.log`,
  `ensaio-site-preview.log`, `test-finance.log`).

Reexecução de 30/12/2026 no contrato atual do gateway e com `operator-ui`
separado, usando ambiente isolado no shell (variáveis fictícias
`URBANA_FINANCE_TOKEN`, `HERMES_CHANNEL_ENABLED=false` e
`HERMES_POC_ENABLED=true` não contaminam o Compose): **124 verificações
PASS**, código `0`, incluindo `Location` de `/painel`/`/painel/`, login `200`
em `/login`, bloqueio de `/api/operator/*` direto e ausência de vazamento das
variáveis na saída. O relatório e o log desta execução ficam em `qa/canal/`.

## Limites e pré-requisitos operacionais ainda pendentes

O ensaio local comprova os arquivos versionados e os contratos HTTP simulados
das peças locais; ele **não** comprova nem executou:

1. DNS e certificado público de `painel.urbanadobrasil.com` (o DNS depende de
   janela autorizada; o certificado público do Caddy persistente não foi
   emitido/validado nesta entrega).
2. Capacidade e acesso à VPS compartilhada, Caddy persistente, rede interna
   entre a borda e o projeto, backup da configuração ativa e janela autorizada
   com responsável pela decisão.
3. Publicação das imagens da API, do painel e do gateway fixadas por digest
   imutável; o Compose exige `PAINEL_IMAGE` e `API_IMAGE` por digest.
4. Bootstrap real da CEO pelo procedimento restrito da C01, com senha em
   arquivo privado fora do Git; nenhuma credencial/CEO real foi criada.
5. Aceite comercial/jurídico da I05 e validação externa do receptor/webhooks,
   arquivos, credencial da arquiteta e revisão em ambiente autorizado.
6. Execução do roteiro operacional acima na janela real com registro de tempo,
   revisões, digests, hashes, responsável e resultado em local restrito.
