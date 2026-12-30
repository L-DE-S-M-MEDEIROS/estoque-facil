# Protocolo de sincronização — v1.2.26

Correção na **v1.2.27**: PUTs condicionais não podem usar `print=silent`, `shallow` ou parâmetros de consulta de dados. O envio usa apenas o caminho `.json` e a autenticação, recebendo o JSON de confirmação e o ETag. A sondagem de cache por GET pode continuar usando `print=silent`, pois não envia `If-Match`.

Correção na **v1.2.28**: fingerprints e fusão comparam valores equivalentes na representação do Firebase. Campos nulos/ausentes, nós vazios omitidos, ordem dos registros e números como `0`/`0.0` não representam mudanças no estoque. Zero, falso e texto vazio continuam sendo valores presentes. Isso evita conflitos falsos e downloads repetidos de um estoque inalterado. Linhas temporais são comparadas por ID e pela intenção da movimentação, ignorando saldos derivados. Contagens antigas compartilhadas não bloqueiam novas entradas/saídas posteriores; contagens realmente concorrentes continuam protegidas.

O aplicativo usa snapshots de formato 1 no Firebase Realtime Database. Esta atualização protege os clientes atualizados com compare-and-swap. Ela não habilita, por si só, uma API de operações para site ou agente.

## Leitura e gravação

1. Ler `/workspaces/<workspace>.json` com `X-Firebase-ETag: true` e guardar **o snapshot e seu ETag juntos**. Em Python, `remote_snapshot()` retorna um `RemoteSnapshot`: os campos do retrato continuam acessíveis como dicionário e `.etag` contém o ETag. `.snapshot` é `None` para um nó inexistente.
2. Calcular a proposta sobre a versão lida. A nova `revision` é a anterior + 1 (0 + 1 para nó inexistente).
3. Fazer PUT no mesmo caminho com `If-Match` igual ao ETag lido. Nunca fazer envio incondicional, inclusive no botão de envio manual.
4. HTTP 412 não é sucesso nem motivo para repetir automaticamente aquele PUT. Fazer nova leitura e recalcular a proposta antes de tentar novamente. O desktop limita a três tentativas por ciclo.
5. Confirmar a revisão local enviada e atualizar a base comum somente depois da aceitação. O ETag retornado pelo PUT é guardado no cache; se não houver ETag na resposta, a próxima leitura será completa. Ausência de ETag na leitura bloqueia a gravação.

## Fusão e persistência

`cloud_sync_baseline` é uma tabela **local**, fora do payload exportado, que guarda a última base comum por banco/workspace/conta. Ela é atualizada na mesma transação SQLite que confirma a sincronização ou importa o retrato.

`cloud_sync_write_intent` guarda localmente o identificador e o fingerprint do envio em andamento; o retrato enviado inclui `write_id`. Isso distingue a confirmação de um envio próprio cuja resposta se perdeu de dois lançamentos independentes que, por coincidência, tenham os mesmos IDs, valores e horários. O site deve preservar essa distinção em sua própria estratégia de reenvio.

`sync_merge.py` compara base, local e remoto por registro. Alterações em registros independentes são preservadas. O resultado é validado pelas restrições e integridade do SQLite antes de ser enviado. Saldos derivados de movimentos são recalculados na ordem de data, criação e ID.

Antes de enviar uma fusão, o resultado é gravado localmente em uma transação que confere novamente a revisão local. A base comum passa a ser a leitura remota usada para essa fusão, mas as alterações permanecem pendentes. Assim, uma interrupção antes ou depois do PUT não exige reaplicar deltas e não descarta movimentações feitas durante o envio.

O aplicativo bloqueia a fusão automática quando há edições incompatíveis no mesmo registro, exclusão contra edição, colisão de IDs novos, contagem absoluta concorrente com alteração na mesma linha temporal ou violação das regras do banco. Os dois lados permanecem preservados e o status mostra conflito. Colisões de IDs são **detectadas**, não renumeradas automaticamente.

Na primeira sincronização após atualizar, uma instalação antiga pode não ter a base completa. Se o fingerprint antigo provar que o remoto continua igual, o envio pode prosseguir condicionalmente. Se o remoto e uma cópia local pendente divergirem sem base comum, é necessária revisão; horários não decidem qual cópia vence.

## Condições para integração web

- Todos os clientes que gravam devem usar o protocolo condicional. Clientes antigos continuam capazes de fazer PUT incondicional; atualizar todos os computadores antes de liberar escrita web.
- Uma trava no cliente não substitui regras de segurança no servidor. Esta entrega não altera as regras, permissões nem o workspace de produção.
- O site precisará de autenticação, validação das mesmas regras e política de geração de IDs compatível. Não usar dois contadores locais iguais para novos registros. A camada única de operações para site/agente continua sendo uma próxima etapa.
- Não publicar campos de controle extras no retrato presumindo que os clientes antigos os preservarão.
- Contagens e alterações conflitantes exigem resolução explícita; não converter tudo em somas automáticas.

## Verificação

`test_conditional_sync.py` usa um servidor REST inteiramente em memória com workspace `conditional-sync-test`, ETags, PUT condicional e respostas 412. Não faz escrita no Firebase real. Cobre clientes na mesma revisão, retorno offline, envio manual, limite de tentativas, colisão de IDs, falta de ETag e resposta perdida após commit. Os testes de sincronização existentes cobrem alterações locais durante GET e PUT, rollback e validação do download.
