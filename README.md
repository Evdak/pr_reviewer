# PR Reviewer

AI-агент для автоматического ревью pull request'ов на GitHub. Сервис получает вебхуки GitHub App,
прогоняет diff через LLM с учётом правил команды и оставляет **inline-комментарии к строкам** и
**итоговое summary** одним GitHub Review.

Поддерживаемые модели: **GigaChat** (по умолчанию), **ChatGPT** (OpenAI), **Claude** (Anthropic),
**DeepSeek**, **Qwen** (Alibaba DashScope), **Yandex AI Studio**.

## Как это работает

```
GitHub ──webhook──▶ FastAPI /webhook ──▶ Redis (arq) ──▶ worker
                    проверка подписи                     ├─ PR, diff, .pr-reviewer.yml из base-ветки
                    фильтр событий                       ├─ фильтрация и нумерация строк diff, разбиение на части
                    ответ 202                            ├─ LLM → JSON с замечаниями → валидация
                                                         └─ POST review: inline + summary
```

- **Новый PR** (`opened`, `reopened`, `ready_for_review`) — полное ревью. Черновики пропускаются.
- **Новые коммиты** (`synchronize`) — ревью только изменений после предыдущего ревью бота. SHA
  последнего проверенного коммита хранится в скрытом маркере в теле ревью, поэтому отдельная база не нужна.
  После force-push выполняется полное ревью.
- Если пока шло ревью пришёл новый push, результат не публикуется: для свежего коммита уже стоит своя задача.
- Повторная доставка одного и того же события не создаёт дубликатов (id задачи = PR + SHA).
- Замечания к строкам, которых нет в diff, не теряются: они попадают в summary.
- Нарушения одного правила в одном файле сводятся в один комментарий («Также в строках: 13, 15»).
- Если исправление — прямая замена строк, оно публикуется блоком `suggestion`, и автор может применить
  его кнопкой *Commit suggestion*. Текстовые советы остаются в описании замечания.

### Агентное ревью с LangGraph

В режиме `REVIEW_MODE=auto` GigaChat получает инструменты `list_directory`, `read_file` и
`search_code`. В каждом фрагменте diff модель выбирает между готовым ревью и чтением контекста.
Если в существующей Python-функции изменились строки с `if`, `elif`, `return` или `raise`,
агент сначала ищет места вызова по имени в каталоге модуля и его подкаталогах. Для первой
такой функции во фрагменте поиск занимает одно обращение и до 10 000 символов из общего бюджета.
Модель получает строки вокруг совпадений и может запросить дополнительные файлы.
LangGraph возвращает результаты последующих запросов в диалог. На фрагмент доступно четыре обращения
и 24 000 символов дополнительного текста. Поиск буквальный, до 30 файлов, 30 каталогов и
10 совпадений; об усечении агент получает отметку. Все чтения привязаны к head SHA.
Ошибки связи с MCP после запроса контекста приводят к неполному ревью.

Docker-образ содержит GitHub MCP Server v0.32.0. Для запуска воркера без Docker установите
бинарник этой версии и задайте его путь в `GITHUB_MCP_COMMAND`. Воркер сам запускает stdio-сессию
с токеном текущей установки GitHub App при первом запросе контекста. Конфигурация и публикация
ревью по-прежнему используют клиент GitHub App. Остальные провайдеры в режиме `auto` работают
по diff. Для сравнения задайте `REVIEW_MODE=diff-only`, для обязательного агентного ревью —
`REVIEW_MODE=agent`. Фактический режим указан рядом с названием модели в summary.

### Проверка в PR и блокировка merge

Бот создаёт в PR проверку **AI Review** — рядом с CI. Пока идёт ревью, она в статусе *in progress*,
по итогу — ✅ или ❌ со списком блокирующих замечаний и ссылкой на ревью.

Если модель дважды вернула некорректный ответ для части diff, проверка получает статус *Action required*.
В ревью перечислены непроверенные файлы. Запустите полное ревью кнопкой *Re-run* или командой `/review`.

Проверка падает, если в PR есть **открытые** замечания с важностью не ниже `fail_on`
(по умолчанию `critical`; задаётся в `.pr-reviewer.yml` или `DEFAULT_FAIL_ON`):
- inline-обсуждения бота, которые не *Resolved* и не *Outdated*;
- проблемы файлов (`secret-file` и т.п.), пока файл есть в PR.

Блокирующие замечания помечены прямо в коде: **⛔ блокирует merge**. Чтобы снять блокировку — исправьте код
(обсуждение станет *Outdated*) или отметьте обсуждение как *Resolved*, если замечание неверное. Проверка
пересчитается сама, без обращения к модели.

Свои устаревшие обсуждения (*Outdated* — код в этом месте уже изменён) бот убирает сам при следующем
ревью, чтобы в PR не копились неактуальные замечания. Отключается `resolve_outdated: false`.
С правами по умолчанию (*Contents: Read-only*) бот **сворачивает** такие комментарии с пометкой
*Outdated*: закрывать обсуждения (*Resolve*) GitHub разрешает только тем, у кого есть запись в репозиторий.
Если выдать приложению *Contents: Read & write*, бот будет закрывать их полностью — но тогда у него
появится и техническая возможность пушить в репозиторий.

Чтобы проверка реально запрещала merge, нужна защита ветки — см. [Подключение репозитория](#подключение-репозитория).

С `request_changes: true` бот при блокирующих замечаниях ставит ревью *Changes requested* (красный статус
в Reviewers), а когда блокировок не остаётся — сам снимает его.

> Назначить бота ревьюером вручную нельзя: GitHub разрешает запрашивать ревью только у людей и команд.
> Бот появляется в разделе Reviewers сам — после первого ревью.

### Ручной запуск

Полное ревью всего PR (даже если этот коммит уже проверялся, и даже для draft):
- комментарий **`/review`** в PR — бот поставит 👀 и начнёт ревью. Запускать могут автор PR и участники
  с доступом к репозиторию (owner, member, collaborator);
- кнопка **Re-run** у проверки AI Review;
- кнопка **«Полное ревью»** на странице проверки (*Checks → AI Review*).

### Проверки без модели

До обращения к LLM выполняются детерминированные проверки — по всем файлам PR, включая исключённые `ignore`:

| Правило | Что ловит | Важность |
|---|---|---|
| `secret-file` | закоммиченные `.env`, `credentials.json`, `*.pem`, `*.key`, `id_rsa` и т.п. (`.env.example` — можно) | 🔴 |
| `hardcoded-secret` | ключи AWS/GitHub/Google/Slack/OpenAI/Telegram, private key, пароли и токены в коде; в конфигах (`.env`, yaml, ini) — и без кавычек | 🔴 |
| `junk-file` | `__pycache__`, `*.pyc`, `.DS_Store`, `.idea/`, `node_modules/`, `*.log` | 🟡 |

Найденные секреты **заменяются на `[REDACTED]` до отправки diff в модель**, а файлы из категории
`secret-file` в модель не отправляются вовсе. Сами значения секретов в комментарии не попадают.

Чтобы бот работал только в репозиториях, где его явно включили, задайте `REQUIRE_REPO_CONFIG=true`:
тогда PR без `.pr-reviewer.yml` в основной ветке пропускаются.

## Быстрый старт

### 1. Создайте GitHub App

*Settings → Developer settings → GitHub Apps → New GitHub App*

| Параметр | Значение |
|---|---|
| Webhook URL | `https://<ваш-хост>/webhook` |
| Webhook secret | случайная строка → `GITHUB_WEBHOOK_SECRET` |
| Repository permissions | **Pull requests**: Read & write, **Checks**: Read & write, **Contents**: Read-only, **Metadata**: Read-only, **Issues**: Read-only |
| Subscribe to events | **Pull request**, **Check run**, **Issue comment**, **Pull request review thread** |

После изменения прав владелец установки должен их подтвердить: GitHub пришлёт письмо, или откройте
*Settings → Applications → Installed GitHub Apps → приложение → Review request*.

После создания: запишите **App ID** в `GITHUB_APP_ID`, сгенерируйте **private key** и сохраните его
в `secrets/github-app.pem`. Установите приложение (*Install App*) на нужные репозитории или организацию.

### 2. Настройте окружение

```bash
cp .env.example .env
# заполните GITHUB_APP_ID, GITHUB_WEBHOOK_SECRET и ключ хотя бы одной модели
mkdir -p secrets && mv ~/Downloads/<app>.private-key.pem secrets/github-app.pem
```

### 3. Запустите

```bash
docker compose up --build
```

Поднимутся три контейнера: `api` (порт 8000), `worker` и `redis`.

### Локальная разработка без Docker

```bash
uv sync
docker run -d -p 6379:6379 redis:7-alpine
uv run uvicorn pr_reviewer.api.app:create_app --factory --reload
uv run arq pr_reviewer.worker.WorkerSettings
```

Чтобы вебхуки дошли до локальной машины, используйте [smee.io](https://smee.io):

```bash
npx smee-client -u https://smee.io/<канал> -t http://localhost:8000/webhook
```

и укажите URL канала smee как Webhook URL приложения.

## Подключение репозитория

Сервис уже запущен, приложение создано (см. выше). Для каждого репозитория:

**1. Установите приложение на репозиторий.**
*github.com/apps/&lt;имя-приложения&gt;* → *Configure* → *Repository access* → добавьте репозиторий → *Save*.

**2. Добавьте правила.** Скопируйте [.pr-reviewer.example.yml](.pr-reviewer.example.yml) в корень
репозитория как `.pr-reviewer.yml`, поправьте `rules` под команду и **смержите в основную ветку** —
правила читаются оттуда, а не из ветки PR. Если на сервисе `REQUIRE_REPO_CONFIG=true`, без этого файла
бот репозиторий не трогает.

Главные настройки:

| Параметр | Что делает | По умолчанию |
|---|---|---|
| `fail_on` | с какой важности открытые замечания роняют проверку: `none` / `info` / `minor` / `major` / `critical` | `critical` |
| `request_changes` | при блокирующих замечаниях ставить ревью *Changes requested* | `false` |
| `min_severity` | замечания ниже этого уровня не публикуются вовсе | `minor` |
| `max_comments` | сколько inline-комментариев максимум в одном ревью | `20` |
| `resolve_outdated` | закрывать свои устаревшие обсуждения | `true` |

**3. Откройте тестовый PR.** В блоке проверок появится **AI Review** (жёлтая, пока идёт ревью), затем
ревью от бота. Если не появилась — смотрите *настройки приложения → Advanced → Recent Deliveries*:
там видно, дошёл ли вебхук и что ответил сервис.

**4. Запретите merge при непройденной проверке.** Проверка должна хотя бы раз отработать в репозитории
(шаг 3), иначе её не будет в списке.

*Вариант A — Rulesets (новый интерфейс):*
*Settings → Rules → Rulesets → New ruleset → New branch ruleset* →
- *Enforcement status*: **Active**;
- *Target branches*: **Add target → Include default branch**;
- включите **Require status checks to pass** → *Add checks* → введите **AI Review** → выберите;
- *Create*.

*Вариант B — классическое правило:*
*Settings → Branches → Add branch protection rule* (или *Add classic branch protection rule*) →
- *Branch name pattern*: `main`;
- **Require status checks to pass before merging** → в поиске введите **AI Review** → выберите;
- *Create*.

Теперь при ❌ кнопка *Merge* недоступна (кроме администраторов, если не включено *Do not allow bypassing*).

**5. (Необязательно) `request_changes: true`.** Бот при блокирующих замечаниях ставит *Changes requested* —
это хорошо заметно в разделе Reviewers, и бот сам снимает статус, когда блокировок не остаётся. Надёжно
запрещает merge именно проверка **AI Review** из шага 4: учитывает ли GitHub ревью приложения в правиле
*Require approvals*, зависит от настроек репозитория, поэтому полагаться только на него не стоит.

## Настройка моделей

Модель по умолчанию задаётся `LLM_PROVIDER`. Ключи хранятся только в окружении сервиса.

| Провайдер | `LLM_PROVIDER` | Переменные | Модель по умолчанию |
|---|---|---|---|
| GigaChat | `gigachat` | `GIGACHAT_CREDENTIALS`, `GIGACHAT_SCOPE` | `GigaChat-2-Max` |
| ChatGPT | `openai` | `OPENAI_API_KEY` | `gpt-4.1` |
| Claude | `anthropic` | `ANTHROPIC_API_KEY`, `ANTHROPIC_EFFORT` | `claude-opus-5-5` |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` | `deepseek-chat` |
| Yandex AI Studio | `yandex` | `YANDEX_API_KEY`, `YANDEX_FOLDER_ID` | `yandexgpt-5.1` |
| Qwen | `qwen` | `QWEN_API_KEY`, `QWEN_BASE_URL` | `qwen-plus` |

Модель любого провайдера меняется через `<ПРОВАЙДЕР>_MODEL`.

**Яндекс.** Для сервисного аккаунта назначьте роль `ai.languageModels.user` на каталог и создайте API-ключ
с областью действия `yc.ai.languageModels.execute`. Запишите секрет ключа в `YANDEX_API_KEY`,
идентификатор каталога в `YANDEX_FOLDER_ID`. Выберите `LLM_PROVIDER=yandex` для всего сервиса
или `model.provider: yandex` в настройках репозитория. В `YANDEX_MODEL` и `model.name`
поддерживаются короткое имя (например, `aliceai-llm`) и полный URI `gpt://<каталог>/<модель>`.
Для полного URI каталог уже указан в имени. [Модели Яндекса](https://aistudio.yandex.ru/ru/docs/ai-studio/concepts/generation/models).

**GigaChat.** `GIGACHAT_CREDENTIALS` — это *ключ авторизации* из личного кабинета
[developers.sber.ru](https://developers.sber.ru/studio). `GIGACHAT_SCOPE`: `GIGACHAT_API_PERS` для физлиц,
`GIGACHAT_API_B2B` / `GIGACHAT_API_CORP` для юрлиц. TLS-сертификаты API выпущены НУЦ Минцифры:
скачайте корневой сертификат с [gosuslugi.ru/crt](https://www.gosuslugi.ru/crt), положите его в `secrets/`
и укажите `GIGACHAT_CA_BUNDLE_FILE=/secrets/russian_trusted_root_ca.cer`.

**Claude.** Используется Anthropic SDK. `temperature` не передаётся: актуальные модели Claude его не
принимают. Глубину рассуждений задаёт `ANTHROPIC_EFFORT` (`low`…`max`). Если модель откажется отвечать,
серверный fallback (`ANTHROPIC_FALLBACKS=true`) повторит запрос на другой модели.

## Правила репозитория: `.pr-reviewer.yml`

Положите файл в корень репозитория (пример: [.pr-reviewer.example.yml](.pr-reviewer.example.yml)).
Главная его часть — `rules`: замечания, которые ревьюеры пишут снова и снова. Модель ссылается на `id`
правила в комментарии.

```yaml
language: ru
max_comments: 20
min_severity: minor
ignore: ["migrations/**"]
rules:
  - id: no-print
    description: "Не использовать print() для логирования — только logger"
    paths: ["**/*.py"]
```

Файл читается **из базовой ветки PR**, а не из ветки автора, поэтому PR не может изменить правила
своего же ревью. Изменения в `.pr-reviewer.yml` начинают действовать после их merge.

## Безопасность

- Вебхуки без корректной подписи `X-Hub-Signature-256` отклоняются (если секрет не задан, отклоняются все).
- Заголовок, описание и diff PR передаются модели как недоверенные данные, и в промпте прямо сказано не
  выполнять инструкции из них. Правила и инструкции команды идут в системный промпт.
- Installation token короткоживущий и выдаётся только на установленные репозитории.

## Тесты

```bash
uv run pytest
uv run ruff check src tests
```

## Структура

```
src/pr_reviewer/
├── api/          # FastAPI: вебхук, проверка подписи
├── github/       # авторизация GitHub App, REST-клиент
├── llm/          # провайдеры: gigachat, openai-совместимые (ChatGPT/DeepSeek/Qwen/Yandex), anthropic
├── review/       # diff, промпты, движок, публикация, проверки (checks/gate), секреты, конфиг репозитория
├── service.py    # сценарий ревью одного PR
└── worker.py     # arq-воркер
```
