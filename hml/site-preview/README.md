# Prévia privada do site por HTTPS

A entrega prepara a mesma imagem candidata do site para os dois endereços
restritos de prévia, sem alterar DNS, VPS, proxy compartilhado ou serviços
reais. O ensaio local é uma simulação reproduzível; o roteiro para o ambiente
real continua pendente de inventário e autorização operacional.

## Configuração versionada

- `compose.preview.yaml`: projeto `urbana-site-preview`, separado do projeto do
  Connect. O serviço `site-preview` usa `SITE_IMAGE` fixada por digest, recebe
  no máximo 0.25 CPU, 256 MiB de memória e 128 processos, roda com raiz somente
  leitura, `/tmp` em tmpfs limitado, `cap_drop: ALL` e `no-new-privileges`.
  Fica apenas na rede interna `preview_edge` (bridge com gateway isolado), sem
  portas publicadas e sem volumes. O ambiente mínimo apresenta os dois hosts
  públicos da prévia, o host reservado de painel, a origem HTTPS e
  `NEXT_TELEMETRY_DISABLED=1`; não há identificador de medição nem variável ou
  segredo do Connect.
- `Caddyfile.preview`: blocos para incluir no Caddy compartilhado. Cada host
  (`PREVIEW_A_HOST` e `PREVIEW_B_HOST`) tem autenticação básica própria
  (`PREVIEW_A_USER`/`PREVIEW_A_AUTH_HASH` e
  `PREVIEW_B_USER`/`PREVIEW_B_AUTH_HASH`), encaminha à mesma imagem em
  `site-preview:3000` e responde `401` sem credencial válida. As duas rotas
  enviam `Cache-Control: private, no-store`,
  `X-Robots-Tag: noindex, nofollow, noarchive`, CSP restrita à própria origem
  (sem scripts externos de medição), `Referrer-Policy: no-referrer`,
  `X-Content-Type-Options: nosniff` e
  `X-Frame-Options: DENY`. `/robots.txt` responde `Disallow: /`. Em produção, o
  HTTPS usa a emissão automática do Caddy compartilhado para os hosts
  confirmados; no ensaio local, usa a CA interna do Caddy.
- `preview.env.example`: variáveis do projeto Compose (`PREVIEW_A_HOST`,
  `PREVIEW_B_HOST`, `PREVIEW_PANEL_HOST` e `SITE_IMAGE`).
- `caddy-preview.env.example`: variáveis do Caddy compartilhado, incluindo os
  hashes de senha distintos por endereço. Os hashes são gerados fora do Git e
  não são entregues ao contêiner do site.
- `rehearse.py`: validação local automatizada com Docker e recursos efêmeros.

Os arquivos privados preenchidos devem ficar fora do Git, com modo `0600`, e
conter somente valores deste ambiente de prévia. Não reutilize tokens do
Connect, do Asaas ou da homologação pública. Os dois arquivos de exemplo não
podem conter valores preenchidos; o ensaio verifica isso.

## Pré-requisitos operacionais ainda pendentes

Nenhuma destas ações foi executada nesta entrega; são pré-condições para o
aceite no ambiente real:

1. Definir e confirmar os dois endereços de prévia no inventário de DNS e
   certificados, distintos de `www`, `urbanadobrasil.com`, `painel` e dos hosts
   de homologação existentes. O I01 registrou o inventário público inicial, mas
   os nomes reservados ainda não foram definidos no DNS. Também definir o host
   reservado de painel que a aplicação não publicará nesta prévia.
2. Confirmar acesso administrativo ao DNS, ao Caddy persistente e à VPS, e
   confirmar a capacidade livre de CPU, memória e disco antes de aplicar. Os
   limites do Compose são declarados, mas o consumo real da VPS não foi medido.
3. Publicar ou selecionar a imagem candidata do site e fixar o digest imutável
   em `SITE_IMAGE` (formato `repositório@sha256:...`). O digest local usado no
   ensaio é apenas evidência reprodutível do S01, não uma promoção de versão.
4. Criar os arquivos privados `preview.env` e `caddy-preview.env` fora do
   repositório, com hosts confirmados, imagem por digest, usuários e hashes
   distintos gerados com `caddy hash-password`, por exemplo:
   `docker run --rm -i --entrypoint caddy <caddy@sha256:...> hash-password`.
5. Guardar cópia do Caddyfile persistente anterior; acrescentar os blocos de
   `Caddyfile.preview` e fornecer as variáveis `PREVIEW_*` ao Caddy
   compartilhado; validar o arquivo completo e recarregar conforme o
   procedimento operacional. O Caddy compartilhado deve alcançar
   `site-preview:3000` pela rede interna do projeto
   (`urbana-site-preview_preview_edge`, ou `<projeto>_preview_edge`) de forma
   persistente, preservando as demais rotas, revisão, arquivos e receptor.
6. Validar no ambiente autorizado, de fora da VPS, os dois endereços por HTTPS
   com certificado público, a autenticação distinta, a ausência de indexação e
   medição, a não exposição de MongoDB/portas internas e a pausa/retomada do
   Connect de teste. Registrar versão, horários e responsável; manter o
   Caddyfile anterior e o destino DNS anterior disponíveis para reversão.

## Ensaio local reproduzível

Requer Python 3, Docker Engine com contexto local por socket Unix
(`DOCKER_HOST` desmarcado) e as imagens já presentes no cache local. O ensaio
não puxa imagens, não altera `/etc/hosts`, DNS, VPS ou serviços reais e usa
nomes `.test` e credenciais aleatórias temporárias, sem registrá-las na saída.

```bash
python3 hml/site-preview/rehearse.py \
  --local-caddy-image caddy:2.11.4-alpine \
  --local-site-image urbana-site:urbana-v1-s01 \
  --local-mongo-image mongo:8.0
```

O ensaio resolve cada imagem local para uma referência `@sha256:...`, gera
hashes de senha distintos com o próprio Caddy e executa:

- validação de `Caddyfile.preview` com `caddy validate`, incluindo a rejeição de
  ambiente sem hash de autenticação;
- validação de `compose.preview.yaml` pelo `docker compose config` (imagem por
  digest, limites, ambiente mínimo, rede interna, sem portas publicadas) e dos
  Compose existentes de homologação (base e overlay Asaas), confirmando MongoDB
  sem portas, rede de dados interna e API publicada somente em `127.0.0.1`;
- subida de um Connect de teste **simulado** com MongoDB e API fictícia em
  redes e volumes próprios, marcador no MongoDB e backup `mongodump` em volume;
- subida do serviço `site-preview` real da imagem candidata local e de um proxy
  Caddy local com certificado interno, escutando somente em `127.0.0.1`;
- requisições HTTPS aos dois hosts fictícios: `401` sem credencial ou com
  credencial do outro endereço, `200` com a credencial correta, `/healthz`
  saudável, `robots.txt` bloqueado, `/login` ausente (`404`), cabeçalhos de
  privacidade/noindex e ausência de scripts de medição;
- pausa e retomada do Connect simulado com o site acessível nos dois endereços,
  reaplicação sem duplicar serviços nem perder containers, redes, volumes,
  marcador ou backup, inclusive reaplicando a prévia com o Connect pausado;
- confirmação de que o contêiner do site só está na rede interna da prévia, não
  resolve `mongodb`, não alcança o IP do MongoDB (`ENETUNREACH` no ensaio) e
  nenhum contêiner de banco/API/site publica porta no host.

Os containers, redes e volumes efêmeros do ensaio são removidos ao final.

## Resultados do ensaio local

Execução de 23/12/2026 no worktree da I02, sem dados pessoais ou segredos:

- Docker Engine `29.9.2`, Docker Compose `v5.6.1`.
- Caddy local validado: `v2.11.4` (`caddy@sha256:6aeddd44c3078b0f9a35206472a11420648a79c184603ef95957d0a20044cb2b`).
- Imagem candidata local do S01: `urbana-site@sha256:7be72380d24a6f2e7052aa65b604b388c70536c7dc78362e69153f1f1428861a`.
- MongoDB local de teste: `mongo@sha256:9441accde1ef1963cd2c03f8b375d0e68fd0eec1ee087fb5735a4a688023e4f4`.
- `rehearse.py`: **37 verificações PASS**, código de saída `0`, com os dois
  endereços HTTPS privados servindo a imagem candidata, pausa/retomada do
  Connect simulado preservando o site, reaplicações idempotentes com volumes,
  redes e backup preservados, isolamento do MongoDB e portas internas não
  expostas. O log completo foi guardado fora do repositório em
  `.local/execucao-urbana-v1/evidencias-i02/ensaio.log`.

## Limites da validação

O ensaio comprova a configuração versionada e o comportamento das peças locais
com dados e destinos fictícios. Ele **não** comprova DNS, certificados
públicos, capacidade da VPS, o Caddy persistente, o Connect real, a imagem
publicada no registro nem o acesso externo. Esses pontos dependem dos
pré-requisitos operacionais acima e de uma janela autorizada; qualquer
aplicação real deve validar a configuração e preservar uma cópia anterior para
reversão.
