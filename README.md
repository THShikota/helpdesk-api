# HelpDesk API

API REST para gerenciamento de chamados de suporte técnico. É um projeto de portfólio de desenvolvimento backend com foco em contratos HTTP, persistência relacional, segurança e testes automatizados.

## Estado do projeto

A fundação da API foi aceita. Inclui configuração por ambiente, OpenAPI, logs estruturados, erros HTTP padronizados e endpoints de saúde. O Bloco A da Fase 04 acrescenta a estrutura de persistência e as migrações. A validação do schema em PostgreSQL real pertence ao Bloco B. Os endpoints de negócio seguem planejados.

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

Guarde credenciais reais somente nas configurações privadas do ambiente. O modo de produção rejeita debug e configurações TLS inseguras. O prazo de prontidão limita a espera HTTP. Se o driver síncrono ainda estiver ocupado quando o prazo expirar, a aplicação responde 503 e mantém apenas uma sondagem ativa até ela terminar.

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

### Preparação futura do Bloco B

Após autorizar a execução, prepare a branch isolada `test`, o banco lógico `helpdesk_test`, o endpoint direto e a role exclusiva. Informe as variáveis `TEST_DATABASE_*` no ambiente do terminal, com `ENVIRONMENT=test`. Confirme no provedor que o endpoint pertence à branch de teste antes de habilitar `TEST_ALLOW_DATABASE_RESET=true`. A suíte exige um banco dedicado vazio. O código também valida endpoint, porta, role, nome do banco, versão 17, UTF-8 e collation ICU determinística.

```powershell
& .\venv\Scripts\python.exe -m pytest -m postgres_integration --run-postgres-integration
```

Para inicializar um ambiente autorizado após aplicar as migrações, execute `python -m scripts.bootstrap` com o Python do `venv`. O comando pede a senha do primeiro administrador em um terminal interativo, sem eco. Depois cria as categorias e políticas iniciais ausentes, preservando dados já cadastrados. `python -m scripts.bootstrap --verify` confere o estado em modo de leitura.

## Autor

**Tiago Henrique Shikota**

Desenvolvedor Backend Python

- [Portfólio profissional](https://tiagoshikota.vercel.app/)
- [LinkedIn](https://www.linkedin.com/in/tiago-henrique-shikota-60113192/)
- [GitHub](https://github.com/THShikota)
