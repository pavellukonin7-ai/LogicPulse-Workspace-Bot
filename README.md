# LogicPulse Workspace Bot

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.23-2CA5E0?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![Tests](https://github.com/pavellukonin7-ai/LogicPulse-Workspace-Bot/actions/workflows/tests.yml/badge.svg)](https://github.com/pavellukonin7-ai/LogicPulse-Workspace-Bot/actions/workflows/tests.yml)
[![Version](https://img.shields.io/badge/version-1.3.5--leadpulse-111827)](VERSION)

Единый Telegram-бот для личных планов, командных задач, напоминаний и работы
с AI. Проект объединяет управление задачами, AI-помощника, генератор QR-кодов
и безопасный математический калькулятор в одном интерфейсе.

![Интерфейс LogicPulse Workspace Bot](docs/images/logicpulse-workspace-bot.png)

## Возможности

- личные задачи с городом, датой и временем;
- автоматические напоминания;
- общее командное пространство;
- завершение, удаление и фильтрация задач;
- экспорт командных задач в CSV;
- AI-помощник с подтверждением действий;
- контекст до 20 последних сообщений;
- Cloud.ru Foundation Models и `deepseek-ai/DeepSeek-V4-Pro`;
- генерация крупных QR-кодов в PNG с коррекцией ошибок H;
- безопасный локальный калькулятор;
- SQLite без внешней базы данных;
- работа 24/7 через `systemd`;
- автоматическое переподключение после сетевых ошибок.

## LeadPulse 0.8.0

На стартовом экране доступны общий список предстоящих контактов на сегодня по Москве и список просроченных по всем компаниям владельца. Из обзора открывается актуальная карточка заявки; выполненные планы и закрытые заявки в списки не входят.

Назначенный контакт можно отметить кнопкой «Связались» с подтверждением. Выполненный план сохраняется в заметках, заявка остаётся открытой; новую дату можно назначить отдельно. Устаревшие кнопки не завершают новый план контакта.

В карточку добавлены статусы «В работе» и «Ждём клиента», история заметок и следующий контакт с напоминанием владельцу. Рабочий статус не отмечает первый ответ автоматически. Подробнее: [работа с обращением](docs/LEADPULSE_CRM.md).

Поиск по имени клиента и тексту заявки работает без учёта регистра, вместе с фильтрами и страницами. Запрос сохраняется в карточках; кнопка «Сбросить поиск» возвращает список текущего фильтра. Поиск не использует AI.

Внутри компании доступны фильтры «Все», «Новые», «Просроченные», «Ответили» и «Закрытые». Выбор сохраняется при переходах по списку и возврате из карточки; число совпадений показано отдельно от общих счётчиков компании.

В бот добавлен модуль обращений: компания, клиент, контакт, запрос, задача на первый ответ и напоминание. Отметка ответа завершает связанную задачу Text-to-Action и останавливает напоминание. Напоминания и формы LeadPulse работают без AI.

Сводки за 7 и 14 дней показывают обращения, сохранённые за период, их текущие статусы, просрочки и время до отметки ответа. Период и правила расчёта указаны в самом отчёте.

Через `/leadpulse` можно добавить пустую тестовую компанию или кабинет пилота и задать срок первого ответа. Форма требует подтверждения; пример заявки доступен только для демо. Для создания компаний тот же `LEADPULSE_OWNER_ID` нужно настроить в API Text-to-Action.

Модуль включается через `LEADPULSE_ENABLED=1` после настройки владельца, отдельного токена и API. Подробности и ограничения: [подключение LeadPulse](integrations/leadpulse/README.md).

## Команды

| Команда | Назначение |
|---|---|
| `/start` | Открыть главное меню |
| `/menu` | Вернуться в главное меню |
| `/add` | Создать личную задачу |
| `/team` | Открыть командное пространство |
| `/team_add` | Создать командную задачу |
| `/team_done ID` | Завершить командную задачу |
| `/team_delete ID` | Удалить командную задачу |
| `/team_user Имя` | Показать задачи участника |
| `/team_csv` | Экспортировать задачи в CSV |
| `/ai` | Открыть AI-помощника |
| `/leadpulse` | Обращения LeadPulse, если модуль включён |
| `/calc выражение` | Выполнить вычисление |
| `/cancel` | Отменить текущий сценарий |

Генератор QR-кодов открывается кнопкой **«Создать QR-код»** в разделе
**«Инструменты»**.

## Быстрый локальный запуск

```bash
git clone https://github.com/pavellukonin7-ai/LogicPulse-Workspace-Bot.git
cd LogicPulse-Workspace-Bot
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Заполните `.env`:

```env
BOT_TOKEN=your_telegram_bot_token
# При необходимости: TELEGRAM_PROXY_URL=socks5://127.0.0.1:19050
OPENAI_API_KEY=your_cloud_ru_api_key
OPENAI_BASE_URL=https://foundation-models.api.cloud.ru/v1
OPENAI_MODEL=deepseek-ai/DeepSeek-V4-Pro
TEMPERATURE=0.8
MAX_TOKENS=1000
MAX_CONTEXT_MESSAGES=20
REQUEST_TIMEOUT_SECONDS=120
LOG_LEVEL=INFO
APP_TIMEZONE=Europe/Moscow
```

Запуск:

```bash
python main.py
```

Без `OPENAI_API_KEY` задачи, напоминания, QR-коды и калькулятор продолжат
работать; недоступен будет только AI-помощник.

Если VPS не может стабильно подключаться к `api.telegram.org`, укажите
доступный SOCKS5 proxy в `TELEGRAM_PROXY_URL`. Без этой переменной бот
подключается к Telegram напрямую.

## Установка на Ubuntu 24/7

```bash
sudo bash deploy/install-server.sh
sudo bash deploy/configure-cloudru.sh
```

Проверка:

```bash
systemctl is-active logicpulse-bot.service
bash /opt/logicpulse-bot/LogicPulse_Bot/deploy/check-mvp-ai.sh
journalctl -u logicpulse-bot.service -n 50 --no-pager
```

Подробности: [серверная установка](docs/SERVER_DEPLOY.md) и
[настройка AI-помощника](docs/AI_ASSISTANT.md).

## Структура

```text
.
├── main.py
├── tg_LogicPulse_bot/
│   ├── bot/             # запуск и планировщик
│   ├── config/          # переменные окружения
│   ├── database/        # SQLAlchemy и SQLite
│   ├── handlers/        # команды и сценарии Telegram
│   ├── keyboards/       # inline-интерфейс
│   ├── services/        # AI, QR и калькулятор
│   └── utils/
├── deploy/              # systemd и серверные скрипты
├── docs/
└── tests/
```

## Безопасность

- секреты хранятся только в `.env`;
- `.env`, SQLite-базы, логи и виртуальные окружения исключены из Git;
- AI не изменяет задачи без подтверждения пользователя;
- калькулятор не использует `eval` и блокирует доступ к объектам Python;
- серверный скрипт запрашивает API-ключ скрытым вводом.

Не публикуйте токены Telegram и API-ключи в issues, коммитах или логах.

## Тестирование

```bash
python -m unittest discover -s tests -v
```

В общий набор включены 12 проверок LeadPulse: форма, права доступа, статусы, отмена, напоминания и корректные пустые состояния. Дополнительно доступны 18 интеграционных проверок API с изолированной SQLite. Проверки прав файла токена выполняются отдельно на сервере с установленной службой.

## Автор

**Павел Луконин** — LogicPulse.



