# Deploy na VPS da Hostinger

O workflow de publicação do Urbana Connect envia `hml-<SHA completo>` ao GHCR. A operação manual no mesmo repositório chama o workflow de infraestrutura. O token do job tem leitura do pacote e dura só durante a execução. A VPS resolve a tag para digest, confere que o commit pertence à branch `hml`, usa o perfil Hermes desse commit e executa o Ansible. `check` confere SSH, a sintaxe do Ansible e leitura do GHCR. `apply` baixa o digest, aplica e verifica a prontidão da API no loopback.

## Preparação do host

1. Instale Ansible Core, Docker Compose, Buildx, Git, Python 3 e o cliente Bitwarden. Prepare `~/.local/share/urbana-hml` com acesso privado para `openbot`. Guarde ali o checkout aprovado de infraestrutura em `infra/hml`, um repositório Git bare vazio em `application.git` e os executáveis `ansible-playbook` e `bws` como arquivos ou links controlados pelo operador.
2. Crie `inventory.yml` com destino `localhost`, `ansible_connection: local`, `hml_confirm_isolated: true`, `hml_confirm_shared_host: true` e `hml_acceptance: false`. Defina `hml_dir` e `hml_env_file` como caminhos absolutos do projeto de homologação. Use as imagens fixadas e a API em `127.0.0.1:18082`. O arquivo de ambiente deve ter modo `0600`. Aponte `bitwarden.token` para o token da conta de máquina do projeto de homologação. O Bitwarden entrega `ASAAS_API_KEY`, `ASAAS_WEBHOOK_TOKEN` e `OPENROUTER_API_KEY` apenas durante o `apply`.
3. Instale `ssh-deploy.py` no diretório de operação e gere uma chave SSH exclusiva. Instale a chave pública com `restrict,command="/var/lib/openbot/.local/share/urbana-hml/ssh-deploy.py"` no `authorized_keys` de `openbot`. A chave não abre shell ou túnel. Confira a impressão digital do SSH pela própria VPS e salve a linha completa de `known_hosts`. Configure `HML_VPS_SSH_HOST`, `HML_VPS_SSH_KNOWN_HOST` e `HML_VPS_SSH_KEY` nos segredos do repositório da aplicação. A credencial privada habilita apenas as operações definidas no comando restrito.
4. Execute `check` e depois `apply` para um SHA já integrado em `hml`. O último digest validado fica em `deployed-image`. Para retornar a outra versão compatível com os dados, execute `apply` para o SHA anterior. Atualize o checkout instalado de infraestrutura e o comando restrito quando uma nova versão de IaC aprovada exigir mudança.

Para a homologação principal, instale o comando de `hml/hostinger` com seu
próprio `inventory-main.yml`, diretório de stack e arquivo de ambiente. Configure
`HML_API_PORT=18081` para a prontidão no loopback. O comando principal grava a
referência da API em `deployed-image-main` e segue a seleção de digests do
[roteiro do Hermes](../README.md#implantação-da-imagem-de-retomada-do-hermes).

## Host do painel em homologação

O bloco do host HTTPS do painel está em
[`hml/panel-hml/Caddyfile.panel`](../panel-hml/Caddyfile.panel) e depende da
variável `PANEL_HOST` no ambiente do Caddy compartilhado, igual ao valor do
arquivo privado da stack; na VPS compartilhada sem essa variável, use o mesmo
bloco com `painel.urbanadobrasil.com` literal. Inclua-o somente na janela
autorizada da I06, depois de confirmar DNS e certificado de
`painel.urbanadobrasil.com`, preservando o bloco existente de `app-hml` e
`asaas-hml`. O bloco encaminha apenas ao gateway interno
`panel-gateway:8080` na rede
`urbana-connect-hml-asaas_asaas_webhook_edge`; detalhes, contrato de rotas e
ensaio local estão em [hml/panel-hml/README.md](../panel-hml/README.md).

O receptor existente continua servindo `/painel/revisao`, links profundos,
`/assets/*`, `/api/briefing/architect/*`, webhooks e páginas da cliente em
`app-hml.urbanadobrasil.com`. `/painel` do operador e `/api/operator/*` não
são mais encaminhados por esse host público.

## Webhook estável do Asaas Sandbox

- Use o host dedicado `asaas-hml.urbanadobrasil.com`. Reserve a mudança para seu registro A. O endereço `api-hml` e as rotas existentes ficam sob a operação atual.
- Conecte o Caddy compartilhado à rede Docker externa `urbana-connect-hml-asaas_asaas_webhook_edge`. Preserve essa conexão na definição de Compose do próprio Caddy para que uma recriação do container também a aplique.
- Acrescente o bloco de `Caddyfile.asaas-hml` à configuração persistente do Caddy. Guarde uma cópia do Caddyfile anterior, valide o arquivo completo e recarregue o Caddy em execução. Verifique o Paperclip antes e depois. Se a validação ou o reload falhar, conserve o arquivo anterior. Para reverter uma publicação, restaure-o e retire apenas o registro A dedicado após desativar o callback no Sandbox.
- Confirme no HTTPS público que o webhook sem token retorna HTTP 401, e que os demais caminhos retornam HTTP 404. Registre apenas `PAYMENT_RECEIVED` no Asaas Sandbox usando o token independente do Bitwarden. Antes de pausar o projeto, desative a entrega no Sandbox. Retome a entrega após verificar a saúde.
