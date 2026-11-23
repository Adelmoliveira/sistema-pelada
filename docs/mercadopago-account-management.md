# Gestão de conta Mercado Pago — infraestrutura

Esta etapa cria apenas infraestrutura. A feature flag
`MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED` permanece desabilitada por padrão e
nenhum fluxo de pagamento consulta as novas tabelas ainda.

## Proteção das credenciais

Tokens e segredos de webhook são cifrados separadamente com AES-256-GCM. Cada
valor usa um nonce aleatório de 96 bits e AAD que vincula o ciphertext ao
provedor, à conta, à versão e ao tipo do segredo. A chave dedicada deve ser
fornecida externamente em `PAYMENT_CREDENTIALS_ENCRYPTION_KEY`, codificada em
base64 URL-safe e representando exatamente 32 bytes.

Não existe fallback para `SECRET_KEY`. O banco armazena ciphertext, nonce,
algoritmo e um identificador não reversível da chave, nunca a chave mestra. A
chave não deve ser registrada em logs, persistida no banco ou enviada ao PWA.

## Compatibilidade legada

As associações `provider_account_id` são opcionais. Registros anteriores à
ativação permanecem com `NULL`, sem backfill ou alteração financeira. Nas
próximas etapas, `NULL` identificará cobranças conciliadas pelas credenciais de
ambiente existentes; cobranças associadas usarão a versão histórica da conta
que as criou.

Uma futura ativação exigirá autorização explícita além do papel `manager` e só
será permitida depois da validação da identidade recebedora, verificação do
webhook e teste operacional controlado. Os respectivos marcos já possuem campos
de auditoria no schema, mas nenhuma ativação é implementada nesta etapa.
