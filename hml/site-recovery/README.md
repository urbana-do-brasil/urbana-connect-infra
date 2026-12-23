# Recuperação do site institucional

O ensaio local valida a troca de destino, uma falha da aplicação e o retorno ao estado anterior no Caddy. As respostas da aplicação e dos provedores são simuladas. O ensaio reutiliza a configuração versionada do receptor para verificar o encaminhamento das rotas existentes.

## Inventário para a janela

Registre em local restrito os seguintes dados e a data de coleta.

| Área | Evidência |
|---|---|
| DNS | Provedor, responsáveis, domínio canônico, registros e TTL do domínio raiz e de www, destino do Google Sites e configuração de redirecionamento |
| Certificados | Nomes cobertos, emissor, validade e verificação TLS do domínio raiz, www, das duas prévias e do painel |
| VPS | Capacidade e consumo observados de CPU, memória e disco, escopo do proxy compartilhado, restrições de rede e limites dos serviços |
| Versões | Versão do Caddy, revisão da configuração e referências imutáveis das imagens ativa, candidata e de recuperação |
| Prévia | Dois endereços distintos, com isolamento e acesso restrito, separados do site e do painel públicos |
| Recuperação | Pessoas com acesso ao DNS, Google Sites e VPS, localização das cópias e evidência de acesso autorizado |
| Rotas existentes | Revisão da arquiteta, links profundos, arquivos, API de briefings e receptor. Verificar também a credencial da arquiteta sem registrá-la |

A configuração versionada de homologação separa a rede interna de dados e limita a porta publicada da API ao loopback. O receptor existente encaminha as rotas da arquiteta e do operador ao painel, além dos webhooks e páginas da cliente à API. Confira a configuração efetivamente ativa antes de mudar qualquer rota.

## Ensaio local reproduzível

Use Python 3, um Docker local por socket Unix e uma imagem oficial do Caddy disponível no cache da máquina.

```bash
python3 hml/site-recovery/rehearse.py --local-caddy-image caddy:2.11.4-alpine
```

O ensaio usa nomes fictícios, publica uma porta aleatória em loopback, cria uma rede interna para o receptor e usa a imagem local pelo identificador imutável. Primeiro valida um destino legado simulado e os caminhos existentes. Depois recarrega o Caddy para servir a versão candidata, desliga essa versão para observar a falha e restaura a configuração anterior. Por fim, recupera a versão candidata e repete a troca. Os recursos efêmeros são removidos ao terminar.

A prova local usa HTTP e dados fictícios. Valide HTTPS e restrições das prévias, capacidade da VPS e recuperação com os artefatos da versão candidata no ambiente de teste autorizado.

## Roteiro de recuperação

1. Identifique se a falha está na entrada do site, na aplicação ou na configuração do proxy. Registre origem, versão, primeira ocorrência e impacto. Reserve uma janela e uma pessoa responsável pela decisão.
2. Se a versão recém-ativada falhar, restaure o digest anterior e a configuração correspondente, ou mantenha a versão indisponível fora da rota até concluir a recuperação. Preserve volumes. Confirme a saúde da aplicação, a identidade da versão e as rotas pelo proxy.
3. Se o ajuste do proxy causar a falha, valide e recarregue a cópia anterior do Caddy por meio do procedimento operacional autorizado. Compare o encaminhamento do site, da revisão, dos arquivos e do receptor com o inventário. Preserve a configuração dos demais serviços.
4. Se for necessário retornar ao Google Sites, restaure o vínculo do domínio no Google Sites e os registros documentados na janela. Valide DNS e HTTPS em ambos os domínios, considerando TTL e resolução de redes diferentes. Confira o redirecionamento e os caminhos publicados. Não recrie registros de outras aplicações.
5. Confirme também a navegação em celular, o destino do WhatsApp sem disparar mensagem e o isolamento do painel. Registre horário, resultados e decisão. Mantenha o Google Sites acessível à equipe até validar a recuperação.

O procedimento de recuperação acima depende das verificações reais do inventário e do aceite operacional. O ensaio local não altera DNS, proxy, aplicação ou dados nos ambientes compartilhados.
