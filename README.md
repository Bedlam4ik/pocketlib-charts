# PocketLib

PocketLib — приложение для PocketBook с поиском книг и манги, рекомендациями и локальной библиотекой. Сборка ARMv7 ориентирована на PocketBook InkPad 4 (PB743G).

В этом репозитории публикуются подборки, списки прокси, код сборщика и подписанные обновления PocketLib.

## Для читалки

- **PocketLib уже установлен.** Откройте «Настройки» → «PocketLib и устройство» → «Проверить обновления». Пакеты и списки изменений доступны на [GitHub Releases](https://github.com/xBedlam/pocketlib-charts/releases).
- **Первая установка.** Требуется отдельный USB-архив. Установочный архив пока не опубликован.

## Использованные проекты

- **PocketBook SDK** используется при сборке интерфейса для читалки. [PocketBook SDK 6.5](https://github.com/pocketbook/SDK_6.3.0/tree/6.5)
- **Xray-core**, **V2Fly domain-list-community** и **AmneziaWG Go** используются для сетевых подключений. [Xray-core](https://github.com/XTLS/Xray-core) · [V2Fly domain-list-community](https://github.com/v2fly/domain-list-community) · [AmneziaWG Go](https://github.com/amnezia-vpn/amneziawg-go)
- **fb2cng** конвертирует FB2, **go-qrcode** генерирует QR-коды, **Lucide** служит основой для иконок. [fb2cng](https://github.com/rupor-github/fb2cng) · [go-qrcode](https://github.com/skip2/go-qrcode) · [Lucide](https://github.com/lucide-icons/lucide)
- Для подключения Яндекс Книг использовалась документация **Poklio** и **yandex-book-api**. Поисковый запрос реализован с опорой на **Yandex Books Desktop**. [Poklio](https://github.com/ArkHak/poklio) · [yandex-book-api](https://github.com/stepan163s/yandex-book-api) · [Yandex Books Desktop](https://github.com/Gorbachevvv/yandex-books-desktop)
- **Monosans**, **FreeHarbor** и **Litport** публикуют списки кандидатов для резервного подключения. PocketLib проверяет доступность конкретного каталога через прокси на устройстве. [Monosans](https://github.com/monosans/proxy-list) · [FreeHarbor](https://github.com/Leechuihui/FreeHarbor) · [Litport](https://github.com/litportnet/free-proxy-list)

Версии компонентов, условия лицензий и уведомления об авторских правах перечислены в [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt).

## Для работы со сборщиком

| Путь | Содержимое |
| --- | --- |
| `nyt.json`, `yandex-week.json`, `hardcover-month.json`, `hardcover-year.json` | Готовые подборки по адресам, которые используют установленные версии PocketLib |
| `hardcover-mood.json.gz`, `mood-sync/` | Полный каталог, индекс синхронизации и обновления каталога по жанрам и настроению |
| `mood-menu.json` | Настройки меню, из которых сборщик формирует меню в индексе синхронизации |
| `data/` | Входные данные, архив метаданных изданий и прогресс сборщика |
| `scripts/`, `tests/` | Сборщик, автоматические тесты и эталонные данные ручной проверки биографий |
| `proxy-candidates.json` | Кандидаты для резервного подключения из Monosans, FreeHarbor и Litport |
| `.github/workflows/ | Расписания, ручные запуски и публикация данных через GitHub Actions |

Диагностические отчёты создаются в `reports/` и доступны в артефактах соответствующих запусков. Для продолжения обработки сборщик использует прогресс из `data/`.

## Локальный запуск

Запускайте команды из корня репозитория.

```sh
python3 -m pip install requests beautifulsoup4 Pillow text-unidecode
PYTHONPATH=scripts python3 -m unittest discover -s tests
```

Ежедневный сборщик запускается командой `python3 scripts/update_other_charts.py`. Еженедельный запуск использует `scripts/fantlab_catalog.py`, `scripts/update.py` и `scripts/update_mood.py`. Подробные параметры и публикация описаны в [GitHub Actions](.github/workflows).

Списки прокси собираются на 32-й минуте каждого часа через [GitHub Actions](.github/workflows/proxy-candidates.yml).
