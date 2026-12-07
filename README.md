# Подборки PocketLib

Репозиторий публикует книжные подборки для PocketLib. Подписанные обновления программы доступны в [Releases](https://github.com/xBedlam/pocketlib-charts/releases).

| Путь | Содержимое |
| --- | --- |
| `nyt.json`, `yandex-week.json`, `hardcover-month.json`, `hardcover-year.json` | Готовые подборки по адресам, которые используют установленные версии PocketLib |
| `hardcover-mood.json.gz`, `mood-sync/` | Полный каталог, индекс синхронизации и обновления каталога по жанрам и настроению |
| `mood-menu.json` | Настройки меню, из которых сборщик формирует меню в индексе синхронизации |
| `data/` | Входные данные, архив метаданных изданий и прогресс сборщика |
| `scripts/`, `tests/` | Сборщик, автоматические тесты и эталонные данные ручной проверки биографий |
| `.github/workflows/` | Расписания, ручные запуски и публикация данных через GitHub Actions |

Диагностические отчёты создаются в `reports/` и доступны в артефактах соответствующих запусков. Для продолжения обработки сборщик использует прогресс из `data/`.

## Локальный запуск

Запускайте команды из корня репозитория.

```sh
python3 -m pip install requests beautifulsoup4 Pillow text-unidecode
PYTHONPATH=scripts python3 -m unittest discover -s tests
```

Ежедневный сборщик запускается командой `python3 scripts/update_other_charts.py`. Еженедельный запуск использует `scripts/fantlab_catalog.py`, `scripts/update.py` и `scripts/update_mood.py`. Подробные параметры и публикация описаны в [GitHub Actions](.github/workflows).
