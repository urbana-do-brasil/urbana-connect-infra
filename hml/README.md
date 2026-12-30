# Homologação isolada

O projeto Compose `urbana-connect-hml` sobe API, MongoDB, Hermes e um proxy de saída para o modelo. Só a API é publicada, no loopback do destino. MongoDB não compartilha rede com Hermes. Os volumes do projeto guardam o banco, os anexos privados e o diretório de estado do Hermes.

A configuração e o ensaio local da [prévia privada do site por HTTPS](site-preview/README.md) ficam em projeto Compose separado, sem alterar DNS ou serviços reais nesta entrega.

O host HTTPS do painel em homologação, o gateway interno que encaminha somente as operações permitidas do operador e o ensaio local da [I03](panel-hml/README.md) ficam em `hml/panel-hml/` e no overlay Asaas. O receptor existente mantém `/painel/revisao`, links profundos, recursos, credencial da arquiteta e webhooks; a entrada antiga exata `/painel` (GET/HEAD) recebe redirecionamento temporário ao novo host e `/api/operator/*` permanece 404 no host público.

A troca controlada do operador da [I04](operator-cutover/README.md) desliga `OPERATOR_PANEL_ENABLED`, `OPERATOR_PANEL_API_TOKEN` e `HERMES_POC_ENABLED` na homologação. Só o painel novo autenticado escreve; a conciliação administrativa da fila legada é default-off e usa token próprio apenas na janela autorizada.

## Pré-requisitos

- Um destino Linux com Python 3, Docker Engine 28 ou superior e Compose com suporte a `up --wait` e `start --wait`. O controlador precisa de Ansible. Em uma máquina separada, use SSH e verifique a chave do host. Na VPS compartilhada autorizada, execute localmente e confira a folga de CPU, memória e disco antes de aplicar. O Compose limita CPU e memória por serviço e publica a API somente no loopback. A rede de dados usa uma bridge isolada, sem endereço para processos da VPS.
- Imagens explícitas e compatíveis, carregadas no destino ou disponíveis em um registro autorizado. Registre os digests ou IDs no aceite. A API deve vir da linha `hml` com o simulador e briefing, a partir de `apps/urbana-connect-api/Dockerfile.poc.runtime-jar` ou imagem equivalente com usuário `spring` e `wget`. Use MongoDB 8.0 e uma imagem Squid compatível com `squid.conf`. O `stack.env.example` fixa por digest o Hermes oficial v0.23.6 do Docker Hub para a prova de persistência. Use versões fixas para todas as imagens.
- Aponte `hml_hermes_source` para `integrations/hermes-agent` do checkout local compatível com essas imagens. O playbook copia o perfil e o plugin. Não aponte para um diretório de estado do Hermes.
- Prepare no destino um arquivo privado (modo `0600`) a partir de `stack.env.example`, fora do Git. Use credenciais exclusivas de teste, criptograficamente aleatórias e fixas durante o ciclo. Para testar com um modelo externo, use uma conta de teste aprovada, sem cobrança real. O proxy do Hermes só permite HTTPS para OpenRouter. O Asaas fica desabilitado na configuração padrão e pode ser ligado em um projeto separado descrito abaixo. Disparos de avisos pagos ficam desabilitados.
- Copie `inventory.example.yml` para fora do Git, preencha o destino e confirme `hml_confirm_isolated: true` depois de conferir o isolamento. Para operar na VPS, use `localhost` com `ansible_connection: local` e `hml_confirm_shared_host: true` no inventário de homologação e escolha caminhos próprios para `hml_dir` e `hml_env_file`.

## Operação

Da raiz deste repositório:

```bash
ansible-playbook -i /caminho/seguro/inventory.yml hml/operate.yml -e hml_action=apply
ansible-playbook -i /caminho/seguro/inventory.yml hml/operate.yml -e hml_action=pause
ansible-playbook -i /caminho/seguro/inventory.yml hml/operate.yml -e hml_action=resume
```

`apply` instala a configuração, inicializa o replica set e aguarda a saúde da API e do Hermes. Reaplique com as mesmas imagens e a mesma configuração. Mudanças nos arquivos do proxy, do receptor ou do perfil e plugin do Hermes recriam o serviço correspondente com a configuração atualizada. Uma aplicação com a mesma configuração conserva os containers persistentes. `pause` usa `compose stop` no projeto e `resume` usa `compose start` nos containers existentes. Não use `down --volumes`, `volume prune` ou `--renew-anon-volumes`. Acesse a API no loopback da VPS ou, a partir de um controlador remoto, por túnel SSH.

Esta prova usa o simulador local. Não registre callbacks externos para ela. Se o destino já tiver callbacks de sandbox autorizados, suspenda a entrega no provedor antes da pausa, deixe os turnos terminarem e confira os eventos pendentes. Só reative depois da saúde na retomada e verifique a entrega com um evento sintético novo. A operação usa apenas o projeto Compose da homologação. Na atualização de uma instalação que ainda usa a rede `data`, o primeiro `apply` conecta a API e o MongoDB à nova rede `data_isolated`, preservando os volumes. A rede antiga fica separada e pode ser removida depois de confirmar que está vazia.

A prova de infraestrutura usa as rotas públicas de sessão do Hermes para criar a sessão, enviar o turno e ler o histórico. Um provedor simulado em rede privada permite verificar essa persistência sem enviar dados ao modelo externo. A devolução do atendimento humano à Urba usa as rotas internas do PEE-103.

## Prova integrada com dados fictícios

Em um projeto reservado para a prova, use a API com `BRIEFING_POC_FIXTURES_ENABLED` disponível e declare `hml_acceptance: true` no inventário. O playbook instala um modelo simulado na rede interna do Hermes e ativa as rotas privadas de briefing no simulador. O Asaas permanece desligado. Preserve a mesma configuração de aceite e o mesmo arquivo de ambiente durante o ciclo.

Para um inventário local, execute da raiz do repositório:

```bash
python3 hml/acceptance/check.py /caminho/seguro/inventory.yml /caminho/da/stack /caminho/seguro/stack.env
```

O script semeia no MongoDB apenas a liberação fictícia do briefing. A conversa, a verificação do navegador e a transferência do anexo passam pelas APIs do Urbana Connect. O script deixa o projeto em execução após a última verificação. Use `hml_action=pause` com o mesmo inventário para preservar a prova com o projeto desligado.

## Asaas Sandbox

O modo Asaas opera o projeto `urbana-connect-hml-asaas`, com volumes próprios. Use um diretório, inventário e porta local de API distintos da prova padrão. A API deve ser construída a partir da versão do `urbana-connect` que aceita `ASAAS_PROXY_URL`. O proxy dedicado permite apenas conexões HTTPS a `api-sandbox.asaas.com`. Use `hml_acceptance: true` para verificar separadamente a infraestrutura privada do Sandbox com o modelo local simulado. Esse modelo só emite texto fixo. A cobrança pelo fluxo do Urbana requer o modelo de teste descrito abaixo. A liberação por fixture fica desabilitada em todo o modo Asaas.

No arquivo de ambiente da stack, configure as imagens fixadas e a origem da API no loopback. No projeto `urbana-connect-hml` do Bitwarden Secrets Manager, armazene `ASAAS_API_KEY` do Sandbox, `ASAAS_WEBHOOK_TOKEN` (64 hex) e `BRIEFING_ARCHITECT_TOKEN` (64 hex), além das quatro credenciais `WHATSAPP_*` e `URBANA_FINANCE_TOKEN` quando usados. O token comum `OPERATOR_PANEL_API_TOKEN` foi retirado na I04 e não é mais carregado. O controlador usa um token de máquina do Bitwarden. Guarde o token em um arquivo privado fora do Git. O comando abaixo carrega os segredos no processo do Ansible. O Compose recebe as chaves diretamente, sem interpolar o `$` em um arquivo de ambiente.

```bash
python3 hml/asaas/operate.py apply /caminho/seguro/inventory-asaas.yml \
  --token-file /caminho/seguro/token-bitwarden
```

Em instalações anteriores a este procedimento, execute `apply` uma vez para atualizar os arquivos Compose. Depois, `pause` e `resume` operam os containers existentes sem acesso ao Bitwarden:

```bash
python3 hml/asaas/operate.py pause /caminho/seguro/inventory-asaas.yml
python3 hml/asaas/operate.py resume /caminho/seguro/inventory-asaas.yml
```

Depois de rotacionar uma credencial no Bitwarden, execute `apply` para aplicá-la ao container. O token do Bitwarden permanece no controlador.

O receptor `asaas-webhook:8080` fica na rede Docker privada `urbana-connect-hml-asaas_asaas_webhook_edge`. Para receber entregas reais após aprovação, conecte à rede um ingress TLS autorizado que encaminhe somente `POST /api/payments/asaas/webhook` ao receptor. Configure no Sandbox a URL HTTPS desse caminho, o mesmo token do webhook como `authToken` e o evento `PAYMENT_RECEIVED` para o Pix. Use um host dedicado ao callback. O receptor retorna 404 nos demais caminhos, inclusive nas interfaces do simulador e do briefing. A rota administrativa de prontidão responde apenas dentro do próprio receptor.

### Painel da arquiteta e painel do operador

O projeto Asaas publica o painel da arquiteta em `/painel/revisao` no receptor existente e o novo painel do operador pelo host HTTPS dedicado (`PANEL_HOST`, por padrão `painel.urbanadobrasil.com`) através do gateway interno e da sessão individual do Connect. A imagem `PAINEL_IMAGE` é publicada pelo workflow da aplicação como `ghcr.io/urbana-do-brasil/urbana-connect-painel:hml-<sha>`. O `ssh-deploy.py` resolve o digest e passa ao `operate.py`.

O receptor encaminha apenas `/painel/revisao`, links profundos, `/assets/*` e `/api/briefing/architect/*`; `/api/operator/*` permanece 404 no host público e a entrada antiga exata `/painel` (GET/HEAD) redireciona temporariamente ao novo host. O gateway interno encaminha ao Connect somente a allowlist de rotas da sessão individual e nega qualquer outra rota, com exceção da revisão/estáticos. O painel roda como UID 101; a imagem ajusta `/etc/nginx/conf.d` para o entrypoint.

O `BRIEFING_ARCHITECT_TOKEN` é digitado no painel de revisão. O operador autentica-se por sessão individual (cookie `__Host-urbana-operator`), sem token comum; `OPERATOR_PANEL_ENABLED=false`, `OPERATOR_PANEL_API_TOKEN` vazio, `HERMES_POC_ENABLED=false` e `HERMES_CHANNEL_ENABLED=true` (padrão do overlay Asaas) na configuração da homologação. O `stack.env` define `SCHEDULING_BOOKING_URL` (pode ser fictício no ensaio) e `PANEL_POC_TOKEN`, um valor interno das rotas POC do nginx. O `ssh-deploy.py` versionado em `hml/asaas/ssh-deploy.py` deve ser instalado no destino como o comando forçado da chave de deploy, modo 700.

### Painel do operador com sessão individual

A interface nova do painel (Urbana Site) roda no serviço `operator-ui`, fixada
por digest em `OPERATOR_UI_IMAGE`, na rede interna `asaas_delivery`. O
`panel-gateway` encaminha apenas as páginas e `/api/panel/*` para
`operator-ui:3000`, mantém revisão, links profundos, `/assets/*` e a API da
arquiteta no painel legado e redireciona a entrada antiga `/painel` para
`/login` no host do painel. O host público `app-hml` recebe `302` de `/painel`
para o novo host e mantém `/api/operator/*` em `404`.

A primeira conta CEO é criada pelo bootstrap restrito do Connect
(`OPERATOR_IDENTITY_BOOTSTRAP_*`) em um `apply` temporário com overlay privado
contendo o arquivo de senha somente leitura. Depois de confirmar a criação e o
login, remova o overlay e o arquivo e reaplique a configuração padrão; o
bootstrap volta a `false` e a conta permanece. O `stack.env` privado deve
conter `PANEL_HOST=painel.urbanadobrasil.com` e `OPERATOR_UI_IMAGE` por digest. O roteiro e o ensaio da troca controlada, incluindo reversão e conciliação administrativa default-off, estão em `hml/operator-cutover/README.md`.

Para o aceite do provedor, aplique com `hml_acceptance: false`, um modelo de teste com suporte às ferramentas do Hermes e uma chave de teste do OpenRouter, seguindo os pré-requisitos acima. Depois da publicação autorizada do ingress e do registro do webhook:

1. Inicie uma conversa fictícia no simulador da HML. Selecione o serviço, aceite os termos e preencha os dados fiscais de teste do contato quando o fluxo solicitar.
2. Escolha Pix e confira no painel do Asaas Sandbox que o Urbana criou a cobrança para o contato fictício.
3. Confirme a cobrança no Sandbox. No histórico de entregas, confira o evento `PAYMENT_RECEIVED` e a resposta HTTP de sucesso.
4. Volte à mesma conversa e confirme que o briefing foi liberado e abre no navegador autorizado.

A publicação do ingress e o registro do webhook são operações separadas do playbook. O merge em `hml` do Urbana Connect publica a imagem; a implantação sob demanda chama o Ansible na VPS e aplica o resultado. A migração desse acionamento está descrita na [issue #1](https://github.com/urbana-do-brasil/urbana-connect-infra/issues/1).

Para verificar o acesso ao pacote privado do Hermes, instale o comando SSH
restrito aprovado de cada ambiente e execute `check` para a mesma revisão de
`hml` após a publicação das duas imagens. A homologação principal e o QA do
Asaas baixam a candidata e a reserva pelos digests com a credencial temporária
do deploy. Registre as linhas de confirmação dos dois ambientes. O `check`
preenche o cache de imagens do Docker e deixa os serviços em execução.

## Implantação da imagem de retomada do Hermes

O `apply` normal usa a candidata de [hermes-release.json](hermes-release.json)
nos dois ambientes. Antes de mexer na stack, baixa a candidata e a reserva.
Uma falha nessa etapa interrompe a operação. O arquivo privado
`hermes-deployed-<projeto>.json` só é escrito depois que o Compose terminou
com sucesso e o container do Hermes está saudável com o digest esperado.
O modo de aceite com provedor fictício (`hml_acceptance: true`) usa a imagem
do arquivo de ambiente, a menos que o inventário defina
`hml_manage_hermes_release: true` para testar também os digests aprovados.

1. Use a mesma revisão da infraestrutura para os dois destinos. Confirme os
   digests e a reversão no [ensaio da Infra #14](https://github.com/urbana-do-brasil/urbana-connect-infra/issues/14#issuecomment-7563556598).
2. Execute `check` e `apply` no QA do Asaas. Com uma conversa fictícia, assuma o
   atendimento, registre um fato, devolva à Urba e confirme o silêncio até a
   próxima pergunta. A resposta seguinte deve usar o fato. Compare o digest
   no container e no registro do projeto ao reaplicar.
3. Repita na homologação principal com o inventário próprio e o mesmo digest.
   A API principal atende no loopback e pode usar o simulador autenticado.
   Com o provedor fictício, use `QA-RETOMADA: quero atendimento humano` como
   primeiro turno. Grave `Identificador confirmado: PROVA-ABC123` no
   atendimento humano e, depois da devolução, envie
   `QA-RETOMADA: qual foi o identificador combinado?`. O provedor só devolve
   o identificador se ele tiver chegado no histórico do modelo.

Para voltar à reserva, reaplique a mesma configuração e inventário com
`hml_hermes_rollback=true` como variável extra do Ansible na homologação
principal. No QA do Asaas, acrescente `--hermes-rollback` ao `apply` do
operador do Sandbox e use os mesmos digests da API e do painel em
`--api-image` e `--panel-image`. Mantenha o perfil e as credenciais do
ambiente. Essa operação baixa a reserva aprovada mesmo se a candidata
estiver indisponível. Confira o digest ativo e refaça a devolução fictícia.

Revise atualizações da base oficial mensalmente e antecipe correções de
segurança relevantes. Faça o build e os testes de contrato no PR do Connect,
publique a candidata e a reserva e repita o ensaio de reversão antes de
atualizar os digests por PR na infraestrutura.

## WhatsApp Cloud API (Meta)

O mesmo overlay `compose.asaas.yaml` liga o canal oficial do WhatsApp na homologação. O proxy `asaas-egress` passa a permitir `graph.facebook.com` além do Asaas Sandbox. A API envia pela Graph API através de `WHATSAPP_PROXY_URL` e recebe eventos em `POST /api/webhook`.

No projeto `urbana-connect-hml` do Bitwarden Secrets Manager, armazene as quatro credenciais, todas ou nenhuma:

- `WHATSAPP_ACCESS_TOKEN`: token de usuário de sistema com acesso ao número de teste.
- `WHATSAPP_PHONE_NUMBER_ID`: identificador do número no WhatsApp Business.
- `WHATSAPP_VERIFY_TOKEN`: valor hexadecimal de 64 caracteres criado por você para o desafio `GET`.
- `WHATSAPP_APP_SECRET`: App Secret do aplicativo da Meta, 32 caracteres hexadecimais, usado na assinatura `X-Hub-Signature-256`.

Quando as quatro estão ausentes, o `apply` segue sem o canal e registra isso na saída. Com qualquer combinação parcial, o `apply` falha antes de tocar nos containers.

Na VPS da Hostinger, configure `HML_ORIGIN=https://app-hml.urbanadobrasil.com`, `BRIEFING_COOKIE_SECURE=true` e `HML_API_PORT=18082` no arquivo privado da stack e execute `apply`. O formulário fiscal, os termos, o briefing e o consentimento usam a origem HTTPS. O cookie de sessão do briefing usa HTTPS e o deploy verifica a prontidão em `127.0.0.1:18082`. Para a prova isolada da issue #2, use o arquivo próprio com origem HTTP no loopback.

O host `app-hml.urbanadobrasil.com` publica `GET`/`POST /api/webhook` e as páginas do cliente em `/pagamento/dados-fiscais/*`, `/fiscal-assets/*`, `/briefing/*`, `/briefing-assets/*`, `/consentimento-menores/*`, `/consentimento-assets/*` e `/termos/*`. Após o deploy, abra os links de uma contratação fictícia a partir de um navegador fora da VPS e confira a verificação de acesso do briefing.

Depois do `apply`, registre no aplicativo da Meta a URL `https://app-hml.urbanadobrasil.com/api/webhook`, o mesmo `WHATSAPP_VERIFY_TOKEN` e a inscrição no campo `messages`. O número de teste da Meta só envia para até cinco destinatários verificados, e o token temporário expira em 24 horas; use um token de usuário de sistema para o ciclo de homologação.

O webhook responde depois do turno do Hermes. Um turno acima de 20 segundos faz a Meta reenviar o mesmo evento; a aplicação deduplica pelo id da mensagem, mas o primeiro envio pode atrasar. Para lotes maiores, evolua para confirmação imediata com processamento assíncrono.

### Canal Hermes e revisão fiscal (#142)

O overlay `hml/asaas/compose.asaas.yaml` provisiona explicitamente a recepção oficial pelo Hermes sem simulador:

```yaml
HERMES_CHANNEL_ENABLED: ${HERMES_CHANNEL_ENABLED:-true}
HERMES_POC_ENABLED: 'false'
PAYMENTS_POC_API_ENABLED: 'false'
BRIEFING_POC_FIXTURES_ENABLED: 'false'
OPERATOR_PANEL_ENABLED: 'false'
OPERATOR_PANEL_API_TOKEN: ''
OPERATOR_LEGACY_RECONCILIATION_ENABLED: 'false'
```

- **Ativação:** o padrão do overlay liga o canal oficial; o arquivo privado da stack pode registrar `HERMES_CHANNEL_ENABLED=true`. O simulador, suas rotas, filas e dados fictícios, o painel legado, o token comum, a API POC de pagamentos e a conciliação legada seguem fechados. A revisão fiscal acompanha o canal quando `ASAAS_ENABLED=true`; `URBANA_FINANCE_TOKEN` continua exclusivo e opcional, e ausente mantém a fila em `403`.
- **Reversão:** defina `HERMES_CHANNEL_ENABLED=false` no arquivo privado da stack, fora do Git, e reaplique o mesmo overlay com `apply`, preservando volumes, MongoDB e histórico. O webhook volta ao fluxo anterior sem religar simulador, painel legado, token comum ou dados fictícios. Não use `down --volumes`.
- **Teste isolado:** `python3 hml/asaas/test_compose.py` renderiza o Compose com o overlay nos estados padrão, ligado explícito e reversão desligada, conferindo os bloqueios; não exige daemon Docker, VPS, deploy ou segredos.

## Evidência de aceite

1. Aplique em destino limpo. Confirme `GET /api/v1/health` (HTTP 200, `OK`) e `GET /api/v1/readiness` (HTTP 200, `READY`). Registre os IDs dos containers persistentes e nome, data de criação e montagem dos três volumes com `docker volume inspect urbana-connect-hml_mongo urbana-connect-hml_attachments urbana-connect-hml_hermes`.
2. Use o simulador autenticado em `POST /api/poc/conversations/{alias}/messages` com um contato inventado e IDs de eventos únicos. Consulte `GET /api/poc/conversations/{alias}` e confirme que o turno terminou. Use um briefing liberado por fixture fictícia compatível com a versão da API, associado ao mesmo contato. Pela interface privada de briefing, autentique a sessão de teste, envie um arquivo fictício e baixe-o. Guarde o hash SHA-256 do download. Registre o ID da sessão Hermes vinculado à conversa e confirme o histórico via `GET /api/sessions/{sessionId}/messages` a partir da rede privada, usando a chave do servidor Hermes. Guarde cookies, links privados e tokens fora da evidência.
3. Reaplique com as mesmas imagens. Confira que os volumes mantiveram as mesmas datas de criação e que a projeção, o download e a sessão continuam acessíveis.
4. Pause. Registre que não há containers do projeto em execução, que a API ficou indisponível e que os três volumes continuam presentes. Retome, verifique a saúde e consulte o mesmo alias, anexo e sessão. O histórico e o vínculo precisam permanecer, a sessão privada deve funcionar com o cookie original, o download deve ter o mesmo SHA-256 e os volumes devem ser os mesmos. Faça a comparação antes de enviar um novo turno, para evitar confundir persistência com uma eventual rotação de sessão.
5. Anexe os resultados das duas aplicações e da pausa/retomada, os estados dos serviços e as comparações. Não publique tokens, cookies, configuração expandida ou logs integrais.

### Aviso de atendimento humano por e-mail

No QA do Asaas, informe a conta principal em `HML_HANDOFF_MAIL_LOGIN`, o
remetente autorizado em `HML_HANDOFF_MAIL_FROM` e a caixa interna em
`HML_HANDOFF_MAIL_TO`. A conta autenticada e o remetente podem ser diferentes
quando o Google Workspace autoriza o alias no campo De.

Guarde a senha de app com 16 letras, sem espaços, como
`URBANA_HML_SMTP_APP_PASSWORD` no projeto Bitwarden da homologação. Habilite com
`HML_HANDOFF_EMAIL_ENABLED=true` depois de configurar esses valores e aplicar
uma imagem da API com suporte ao remetente separado. O proxy permite apenas
um túnel para `smtp.gmail.com:587` para esse envio. O aviso vem desativado e
pode ser desativado novamente no QA ajustando a opção para `false` e
reaplicando a stack.

### Revisão de duplicidades fiscais

No projeto de homologação do Bitwarden, crie `URBANA_FINANCE_TOKEN` com 32 bytes aleatórios em hexadecimal minúsculo, exclusivos do financeiro. Atualize a cópia da infraestrutura usada pela VPS antes do próximo apply. Só a API da stack Asaas recebe a variável. Se ausente, a API recusa a revisão manual e os demais fluxos continuam disponíveis. Para revogar, retire o segredo do projeto e reaplique. Não inclua a credencial no painel, na URL ou nos registros dos testes.
