# HelpDesk API

API REST para gerenciamento de chamados de suporte técnico. É um projeto de portfólio de desenvolvimento backend com foco em contratos HTTP, persistência relacional, segurança e testes automatizados.

## Estado do projeto

A Fase 04, Banco de dados, foi concluída formalmente em 28/12/2026, após o aceite dos dois blocos. A persistência foi validada em PostgreSQL 17.12 real, incluindo o ciclo das seis migrações, as oito tabelas, os 14 índices explícitos, o bootstrap idempotente e o rollback.

Na Fase 05, Usuários e autenticação, o proprietário aceitou formalmente o Bloco A, Fundação de segurança, em 28/12/2026. A entrega inclui o hash de senhas compartilhado com o bootstrap, a emissão e a validação de JWT de acesso e a identificação de contas por HMAC. A suíte padrão aprovou 173 testes, incluindo 86 novos, com dois skips esperados da integração PostgreSQL. Os novos componentes de segurança atingiram 100% de cobertura de linhas e branches no recorte unitário.

A Fase 05 permanece aberta. Os blocos B, C, D e E aguardam início. Login, endpoints de usuários e validações operacionais de segurança seguem planejados.

## Arquitetura e tecnologias

O projeto usa um monólito modular. FastAPI organiza as rotas e Pydantic Settings valida a configuração. SQLAlchemy síncrono e Psycopg 3 gerenciam a conexão e a sessão por requisição. PostgreSQL 17 é o banco de referência, e Alembic versiona o schema. Docker, Docker Compose e integração contínua são previstos nas etapas correspondentes.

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
& .\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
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

Guarde credenciais reais somente nas configurações privadas do ambiente. O modo de produção rejeita debug e configurações TLS inseguras. O prazo de prontidão limita a espera HTTP. Se o driver síncrono ainda estiver ocupado quando o prazo expirar, a aplicação responde 503 e mantém apenas uma sondagem ativa até ela terminar.

Gere cada chave JWT ou HMAC independentemente com um gerador criptograficamente seguro. Use no mínimo 32 bytes aleatórios por chave, codificados em Base64url canônico sem padding. A configuração verifica o formato, o comprimento após decodificação e a reutilização de material. A entropia depende da geração. Com os grupos de segurança vazios, as rotas de saúde mantêm o comportamento usual e as operações que dependem das chaves ficam indisponíveis. Uma configuração parcial ou inválida é recusada na inicialização.

| Caminho | Resultado |
|---|---|
| `/docs`, `/redoc`, `/openapi.json` | Swagger UI, ReDoc e especificação OpenAPI |
| `GET /health/live` | 200 com `{"status":"alive"}`, independente do banco |
| `GET /health/ready` | 200 com `{"status":"ready"}` quando a sondagem confirma o banco. Sem conexão configurada ou com dependência indisponível, retorna 503 com `SERVICE_UNAVAILABLE` |

Use `http://127.0.0.1:8000/docs` no navegador. Encerre o servidor com Ctrl+C após a verificação.

## Testes e qualidade

Os testes unitários e estruturais rodam sem banco. A suíte de integração do Bloco B usa PostgreSQL 17 dedicado com conexão exclusiva. Ela só é selecionada com `--run-postgres-integration` e exige autorização explícita de limpeza.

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

O ciclo aplica as revisões até o head, reverte até base e reaplica. Ao final da execução aprovada, o schema ficou sem objetos de aplicação e a tabela técnica `alembic_version` ficou vazia.

Para inicializar um ambiente autorizado após aplicar as migrações, execute `python -m scripts.bootstrap` com o Python do `venv`. O comando pede a senha do primeiro administrador em um terminal interativo, sem eco. Depois cria as categorias e políticas iniciais ausentes, preservando dados já cadastrados. `python -m scripts.bootstrap --verify` confere o estado em modo de leitura.

## Autor

**Tiago Henrique Shikota**

Desenvolvedor Backend Python

- [Portfólio profissional](https://tiagoshikota.vercel.app/)
- [LinkedIn](https://www.linkedin.com/in/tiago-henrique-shikota-60113192/)
- [GitHub](https://github.com/THShikota)
