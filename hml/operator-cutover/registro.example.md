# Registro da janela de troca do operador (modelo)

Preencha apenas com dados sinteticos/operacionais. Nao copie nome, telefone,
e-mail, mensagem de cliente, token, cookie, senha, codigo de acesso ou chave.

| Campo | Valor |
|---|---|
| Inicio (UTC) | |
| Fim (UTC) | |
| Responsavel pela decisao | |
| Revisao da infraestrutura (commit) | |
| Digest da imagem da API | |
| Digest da imagem do painel | |
| Digest do gateway (Caddy) | |
| Hash SHA-256 de `hml/asaas/Caddyfile.asaas` | |
| Hash SHA-256 de `hml/asaas/Caddyfile.panel-gateway` | |
| Hash SHA-256 de `hml/asaas/compose.asaas.yaml` | |
| Arquivo anterior do Caddy/stack salvo fora do Git | |
| Sessao CEO conferida (sim/nao) | |
| Sessao atendente conferida (sim/nao) | |
| Reconciliacao: `examined/released/skipped` (1a/2a chamada) | |
| Revisao, links profundos, arquivos, credencial e receptor | |
| Redirecionamento exato de `/painel` conferido | |
| Token comum e simulacao desabilitados | |
| Reversao ensaiada/executada (sim/nao) | |
| Contas/mensagens novas preservadas sem reenvio | |
| Resultado (manter/reverter/interromper) | |

Criterios objetivos de interrupcao usados na decisao: qualquer aceite de
credencial comum ou escrita sem sessao valida; destino de painel/API diferente
do host interno esperado ou resposta 2xx de rota proibida; revisao da arquiteta,
links profundos, recursos estaticos, credencial ou receptor quebrados; fila
legada reconciliada sem auditoria ou com efeito repetido. Em qualquer um deles,
interromper a troca, restringir o painel e restaurar a copia anterior das rotas
e da stack sem reativar token comum.
