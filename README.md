# HelpDesk API

API REST para gerenciamento de chamados de suporte técnico. É um projeto de portfólio de desenvolvimento backend com foco em contratos HTTP, persistência relacional, segurança e testes automatizados.

## Estado do projeto

A Fase 04, Banco de dados, foi concluída formalmente em 28/12/2026, após o aceite dos dois blocos. A persistência foi validada em PostgreSQL 17.12 real, incluindo o ciclo das seis migrações, as oito tabelas, os 14 índices explícitos, o bootstrap idempotente e o rollback.

Na Fase 05, Usuários e autenticação, o proprietário aceitou formalmente o Bloco A, Fundação de segurança, em 28/12/2026. A entrega inclui o hash de senhas compartilhado com o bootstrap, a emissão e a validação de JWT de acesso e a identificação de contas por HMAC. A suíte padrão aprovou 173 testes, incluindo 86 novos, com dois skips esperados da integração PostgreSQL. Os novos componentes de segurança atingiram 100% de cobertura de linhas e branches no recorte unitário.

O proprietário encerrou formalmente o Bloco B, Autenticação, em 28/12/2026, sem observações. O aceite abrangeu a implementação local de login, consulta da identidade autenticada e troca da própria senha, além do controle de tentativas de login e das evidências locais.

O proprietário encerrou formalmente o Bloco C, Gerenciamento de usuários, em 28/12/2026, sem observações. O aceite abrangeu a implementação e as evidências locais das seis operações administrativas. Com as três de autenticação, a Fase 05 chegou a nove operações de negócio.

O proprietário encerrou formalmente o Bloco D, Integração e segurança, em 29/12/2026, sem observações. O aceite abrangeu 29 testes aprovados em PostgreSQL 17.12 isolado, a manutenção da retenção de sete dias e a restauração do banco de testes ao estado de referência.

O proprietário aprovou integralmente o Bloco E e encerrou formalmente a Fase 05, Usuários e autenticação, em 29/12/2026, sem observações. O ajuste da documentação de cabeçalhos de autenticação no OpenAPI fica para a Fase 11, Qualidade e segurança.

A Fase 06, Gerenciamento de chamados, foi encerrada em 30/12/2026 e publicada. Os seis blocos foram concluídos, com 13 endpoints entregues na fase e 24 dos 33 contratos HTTP implementados no projeto. A consolidação final foi publicada em `77f76fa`.

A Fase 07, Permissões e regras de negócio, foi concluída e formalmente encerrada em 31/12/2026. A revisão consolidou o acesso por perfil, titularidade, responsabilidade e estado nos 24 contratos ativos e reforçou os testes de elegibilidade na retomada do atendimento. A próxima etapa prevista é a Fase 08 — SLA e histórico, que inclui comentários públicos, notas internas e consultas autorizadas de interações e histórico.

| Contratos HTTP | Planejados | Implementados |
|---|---:|---:|
| Operações de negócio | 31 | 22 (70,97%) |
| Sondagens de saúde | 2 | 2 |
| Total | 33 | 24 (72,73%) |

As rotas de documentação automática ficam fora desse catálogo.

Os nove contratos de negócio planejados abrangem interações manuais, consulta de histórico, gestão de políticas e consulta de SLA, além de indicadores. A comunicação automática de resolução e o registro transacional de histórico já fazem parte do ciclo de vida implementado.

| Operação | Acesso |
|---|---|
| `POST /api/v1/categories` | Admin. Cria uma categoria ativa e retorna 201 com `Location`. |
| `GET /api/v1/categories` | Usuário ativo. Lista categorias visíveis com filtro de situação, ordenação e paginação. |
| `GET /api/v1/categories/{id}` | Usuário ativo. Somente Admin pode consultar categorias inativas. |
| `PATCH /api/v1/categories/{id}` | Admin. Atualiza nome ou descrição. |
| `PATCH /api/v1/categories/{id}/activation` | Admin. Ativa ou desativa a categoria preservando os vínculos existentes. |
| `POST /api/v1/tickets` | Usuário ativo. Abre chamado próprio com SLA e histórico, com resposta 201 e `Location`. |
| `GET /api/v1/tickets` | Usuário ativo. Retorna 200 com os chamados visíveis, filtros, busca, ordenação e paginação. |
| `GET /api/v1/tickets/{id}` | Usuário ativo. Retorna 200 para chamado no escopo de visibilidade do perfil. |
| `PATCH /api/v1/tickets/{id}` | Proprietário de chamado OPEN sem responsável, Agent responsável ou Admin no ciclo ativo. Edita título, descrição ou categoria e retorna 200. |
| `POST /api/v1/tickets/{id}/assign` | Agent assume para si um chamado OPEN sem responsável. Admin pode atribuir um chamado ativo sem responsável a um Agent elegível. Retorna 200. |
| `POST /api/v1/tickets/{id}/reassign` | Admin transfere um chamado ativo a outro Agent elegível e informa uma justificativa interna. Retorna 200. |
| `PATCH /api/v1/tickets/{id}/priority` | Agent responsável ou Admin altera a prioridade no ciclo ativo. Os prazos pendentes são recalculados desde a abertura. Retorna 200. |
| `POST /api/v1/tickets/{id}/transitions` | Aplica uma das nove transições autorizadas conforme estado, perfil e vínculo. Resolução gera uma única comunicação pública com a solução integral. Retorna 200. |

## Arquitetura e tecnologias

O projeto usa um monólito modular. FastAPI organiza as rotas e Pydantic Settings valida a configuração. SQLAlchemy síncrono e Psycopg 3 gerenciam a conexão e a sessão por requisição. PostgreSQL 17 é o banco de referência, e Alembic versiona o schema. Docker, Docker Compose e integração contínua são previstos nas etapas correspondentes.

Nos fluxos validados em PostgreSQL, as gravações de chamados, SLA, histórico e comunicação de resolução são atômicas conforme a operação. As corridas testadas verificaram revalidação sob locks, preservação dos efeitos legítimos e retorno HTTP 503 quando a responsabilidade mudou para fora do conjunto de usuários bloqueados. Desempenho representativo, proxies externos e rotação HMAC coordenada ficam para as etapas de qualidade e homologação.

## Execução local

É necessário Python 3.13. Os comandos abaixo usam PowerShell e o ambiente virtual `venv` dentro do repositório. Crie-o apenas se o diretório ainda não existir.

```powershell
py -3.13 -m venv venv
```

Instale as versões fixadas do runtime. Para desenvolver e executar os testes, instale também o conjunto de ferramentas.

```powershell
& .\venv\Scripts\python.exe -m pip install -r requirements.txt
& .\venv\Scripts\python.exe -m pip install -r requirements-dev.txt
& .\venv\Scripts\python.exe -m pip check
```

Os dois manifestos fixam dependências diretas e as versões resolvidas das transitivas para Python 3.13. O manifesto de desenvolvimento inclui o de execução.

Use as variáveis do processo ou um arquivo local fornecido explicitamente ao Uvicorn com `--env-file .env`. O arquivo [.env.example](.env.example) enumera as variáveis e pode servir de modelo.

### Inicialização com os valores padrão

```powershell
& .\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
```

| Configuração | Uso |
|---|---|
| `APP_NAME`, `APP_VERSION`, `ENVIRONMENT`, `DEBUG`, `LOG_LEVEL`, `API_PREFIX` | Metadados, ambiente (`development`, `test` ou `production`), logs e prefixo `/api/v1` |
| `DATABASE_URL`, `DATABASE_SSLMODE`, `DATABASE_SSLROOTCERT`, `DATABASE_CHANNEL_BINDING`, `DATABASE_CONNECT_TIMEOUT_SECONDS` | Conexão direta por ambiente. Opções TLS são definidas por essas variáveis. No Neon, o cliente usa `verify-full`, Certifi e channel binding obrigatório |
| `CORS_ORIGINS` | Lista JSON de origens explícitas. O padrão é `[]` |
| `REQUEST_BODY_LIMIT_BYTES`, `READINESS_TIMEOUT_SECONDS` | Até 65.536 bytes por corpo e prazo inicial de 2 s para a resposta da sondagem |
| `DATABASE_LOCK_TIMEOUT_SECONDS`, `DATABASE_WRITE_STATEMENT_TIMEOUT_SECONDS` | Limites transacionais iniciais de 2 s e 5 s para escritas |
| `JWT_SECRET`, `JWT_ISSUER`, `JWT_AUDIENCE` | Grupo JWT configurado em conjunto. O algoritmo HS256 e a validade de 30 minutos são fixos |
| `ACCOUNT_HMAC_KEY`, `ACCOUNT_HMAC_PREVIOUS_KEY` | Chave atual para novas identificações e chave anterior opcional para consultas durante a rotação coordenada |
| `LOGIN_SUSPENDED` | Padrão `false`. Use `true` para suspender o login de forma coordenada em uma rotação emergencial |

Guarde credenciais reais somente nas configurações privadas do ambiente. O modo de produção rejeita debug e configurações TLS inseguras. O prazo de prontidão limita a espera HTTP. Se o driver síncrono ainda estiver ocupado quando o prazo expirar, a aplicação responde 503 e mantém apenas uma sondagem ativa até ela terminar.

Gere cada chave JWT ou HMAC independentemente com um gerador criptograficamente seguro. Use no mínimo 32 bytes aleatórios por chave, codificados em Base64url canônico sem padding. A configuração verifica o formato, o comprimento após decodificação e a reutilização de material. A entropia depende da geração. Com os grupos de segurança vazios, as rotas de saúde mantêm o comportamento usual e as operações que dependem das chaves ficam indisponíveis. Uma configuração parcial ou inválida é recusada na inicialização.

A limitação de login usa o endereço do cliente entregue pelo servidor ASGI. Mantenha `--no-proxy-headers` em conexões diretas. Atrás de proxy, configure no servidor apenas os pares imediatos expressamente confiáveis e faça o proxy sanitizar os cabeçalhos encaminhados. [Configuração de proxy no Uvicorn](https://uvicorn.dev/settings/#http)

| Caminho | Resultado |
|---|---|
| `/docs`, `/redoc`, `/openapi.json` | Swagger UI, ReDoc e especificação OpenAPI |
| `GET /health/live` | 200 com `{"status":"alive"}`, independente do banco |
| `GET /health/ready` | 200 com `{"status":"ready"}` quando a sondagem confirma o banco. Sem conexão configurada ou com dependência indisponível, retorna 503 com `SERVICE_UNAVAILABLE` |

Use `http://127.0.0.1:8000/docs` no navegador. Encerre o servidor com Ctrl+C após a verificação.

## Testes e qualidade

Os testes unitários e estruturais rodam sem banco. Na última execução do Bloco A da Fase 06, a suíte padrão coletou 442 casos, aprovou 405 e registrou 37 skips esperados e zero falhas. A cobertura global foi de 98,96% de linhas, 94,80% de branches e 98,33% combinada. O encerramento documental reaproveitou esses resultados.

Na última execução válida do Bloco B, a suíte padrão coletou 539 casos, aprovou 488 e registrou zero falhas e 51 skips esperados. Foram adicionados 83 casos locais e 14 casos PostgreSQL opt-in de chamados. A cobertura global foi de 99,10% de linhas, 95,48% de branches e 98,55% combinada. O encerramento documental reaproveitou esses resultados.

Na última execução válida do Bloco C, a suíte padrão coletou 623 casos, aprovou 552 e registrou zero falhas e 71 skips esperados. Foram acrescentados 64 casos locais e 20 casos PostgreSQL opt-in. A cobertura global foi de 99,17% de linhas, 95,68% de branches e 98,63% combinada. O encerramento documental reaproveitou essas evidências.

Na última execução válida do Bloco D, a suíte padrão coletou 753 casos, aprovou 666 e registrou zero falhas e 87 skips esperados. Foram adicionados 114 casos locais e 16 casos PostgreSQL opt-in. A cobertura global foi de 99,22% de linhas, 95,90% de branches e 98,69% combinada. O encerramento documental reaproveitou esses resultados.

Na regressão local de E.2.2, a suíte padrão coletou 755 casos, aprovou 666 e registrou zero falhas e 89 skips esperados de PostgreSQL. O bloqueio do driver registrou zero tentativas de conexão. A cobertura global foi de 99,22% de linhas, 95,90% de branches e 98,69% combinada.

Na validação final da Fase 06, a suíte padrão coletou 755 casos, aprovou 666 em 105,98 s e registrou zero falhas e 89 skips esperados. O bloqueio do driver confirmou zero tentativas de conexão PostgreSQL. A cobertura global foi de 99,22% de linhas, 95,90% de branches e 98,69% combinada. Serviços e domínio atingiram 99,57% de linhas e 98,85% de branches. Ruff, formatação, mypy, `pip check` e `pip-audit` passaram.

No Bloco E da Fase 07, a suíte padrão coletou 758 casos, aprovou 669 localmente e registrou 89 skips esperados, zero falhas e zero erros. Os três novos casos verificam que a retomada rejeita responsável inativo, inelegível ou ausente sem alterar o chamado, o SLA, o histórico ou as interações. A cobertura de linhas foi de 99,22% no total e 99,57% em serviços e domínio. A revisão reutilizou a evidência dos 89 testes aprovados em PostgreSQL 17.12 na campanha separada da Fase 06, com zero falhas e zero erros.

No Bloco E, os 89 casos opt-in passaram em PostgreSQL 17.12 dedicado, incluindo os 29 casos de fundação, autenticação e usuários e os dois testes HTTP 503 de concorrência real. Foram verificadas persistência, atomicidade, rollback e disputas de concorrência no recorte implementado. A inspeção final confirmou a restauração do banco de testes e a autorização de reset desabilitada. As integrações são selecionadas com `--run-postgres-integration` e exigem autorização explícita de limpeza.

```powershell
& .\venv\Scripts\python.exe -m pytest
& .\venv\Scripts\python.exe -m pytest --cov=app --cov-branch --cov-report=term-missing --cov-fail-under=85
& .\venv\Scripts\python.exe -m ruff check .
& .\venv\Scripts\python.exe -m ruff format --check .
& .\venv\Scripts\python.exe -m mypy app scripts alembic
& .\venv\Scripts\python.exe -m pip_audit --cache-dir .cache/pip-audit
```

## Estrutura e revisão do banco

Os modelos de `app/models` representam usuários, categorias, chamados, interações, histórico, políticas de SLA, controle de SLA por chamado e tentativas de login. As seis revisões em `alembic/versions` formam uma cadeia linear. A tabela técnica `alembic_version` registra a revisão aplicada.

### Gerar SQL para revisão offline

```powershell
& .\venv\Scripts\python.exe -m alembic heads
& .\venv\Scripts\python.exe -m alembic upgrade head --sql
& .\venv\Scripts\python.exe -m alembic downgrade head:base --sql
```

Os comandos com `--sql` imprimem o DDL para revisão, sem criar conexões. O downgrade online exige ambiente de teste e autorização específica de limpeza.

### Validação em PostgreSQL isolado

Para reproduzir a integração, use um banco `helpdesk_test` dedicado, com endpoint direto e role exclusiva. Forneça `TEST_DATABASE_*` ao processo de teste com `ENVIRONMENT=test`. O pytest e o Alembic leem o ambiente do processo. Confirme a identidade do destino por leitura e habilite `TEST_ALLOW_DATABASE_RESET=true` apenas nesse processo. A suíte exige o schema sem objetos de aplicação e valida endpoint, porta, role, nome do banco, versão 17, UTF-8 e collation ICU determinística.

```powershell
& .\venv\Scripts\python.exe -m pytest -m postgres_integration --run-postgres-integration
```

Na validação de persistência da Fase 04, o ciclo aplicou as revisões até o head, reverteu até base e reaplicou. Ao final daquela execução, o schema ficou sem objetos de aplicação e a tabela técnica `alembic_version` ficou vazia.

Para inicializar um ambiente autorizado após aplicar as migrações, execute `python -m scripts.bootstrap` com o Python do `venv`. O comando pede a senha do primeiro administrador em um terminal interativo, sem eco. Depois cria as categorias e políticas iniciais ausentes, preservando dados já cadastrados. `python -m scripts.bootstrap --verify` confere o estado em modo de leitura.

## Autenticação

| Operação | Contrato |
|---|---|
| `POST /api/v1/auth/login` | Recebe formulário `application/x-www-form-urlencoded` com `username` (e-mail) e `password`. Responde 200 com `access_token`, `token_type: bearer` e `expires_in: 1800` |
| `GET /api/v1/auth/me` | Exige Bearer. Responde 200 com `id`, `name`, `email`, `role` e `is_active` da identidade atual |
| `POST /api/v1/auth/change-password` | Exige Bearer e JSON com `current_password` e `new_password`. Após confirmar a troca e revogar os tokens anteriores, responde 204 sem corpo |

O login considera cinco falhas por conta e 30 por IP em uma janela móvel de 15 minutos. A falha que atinge o limite retorna 401 após a gravação. A tentativa bloqueada recebe 429 com `Retry-After`. O Bloco D verificou esses comportamentos com persistência real e testou cenários de rotação HMAC com chaves sintéticas.

### Retenção de tentativas no ambiente de testes

O comando explícito verifica o banco dedicado e a revisão Alembic. Ele remove tentativas anteriores ao instante UTC de execução menos sete dias, preserva o instante exato do corte e informa a quantidade removida. Use o perfil de teste no ambiente do processo e a autorização temporária de limpeza após conferir o destino.

```powershell
& .\venv\Scripts\python.exe -m scripts.prune_login_attempts
```

## Gerenciamento de usuários

As seis operações exigem Bearer válido e perfil `ADMIN` ativo. Consulte os schemas e os erros no OpenAPI.

| Operação | Contrato |
|---|---|
| `POST /api/v1/users` | Recebe `name`, `email`, `password` e `role`. Retorna 201 com o usuário ativo e o cabeçalho `Location` |
| `GET /api/v1/users` | Retorna 200 com itens e paginação. Aceita `role`, `is_active`, `page`, `page_size`, `sort_by` e `sort_order` |
| `GET /api/v1/users/{id}` | Retorna 200 com o usuário, inclusive se inativo |
| `PATCH /api/v1/users/{id}` | Atualiza `name` e/ou `email` e retorna 200 |
| `PATCH /api/v1/users/{id}/role` | Recebe `role` e retorna 200 |
| `PATCH /api/v1/users/{id}/activation` | Recebe o booleano `is_active` e retorna 200 |

A suíte padrão do Bloco C aprovou 328 testes, incluindo 91 novos casos locais. Os 14 casos opt-in de usuários passaram em PostgreSQL isolado no Bloco D.

## Autor

**Tiago Henrique Shikota**

Desenvolvedor Backend Python

- [Portfólio profissional](https://tiagoshikota.vercel.app/)
- [LinkedIn](https://www.linkedin.com/in/tiago-henrique-shikota-60113192/)
- [GitHub](https://github.com/THShikota)
