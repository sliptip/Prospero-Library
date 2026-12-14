# Проверка Prospero Library

## Как запустить проверки

Соберите интерфейс и установите зависимости по инструкции в [README](../README.md#сборка-интерфейса-и-разработка). Затем запустите автоматические проверки.

```text
python -m unittest discover -s tests -v
python -m pip install playwright
python -m playwright install chromium
python tests/browser_smoke.py
```

GitHub Actions также проверяет запуск собранного Windows EXE и замену файла с последующим перезапуском. [Запуски сборки](https://github.com/sliptip/Prospero-Library/actions/workflows/release.yml)

## Что покрывают тесты

- **Библиотека.** Поиск, фильтрация, ручной порядок, редактирование карточек, сохранение настроек и восстановление SQLite с изображениями.
- **Сканирование.** Импорт PS4 и PS5, различение игры, патча и DLC, несколько корней, отключённый диск, повторное сканирование и переназначение пути. Для сканера используются временные файлы и подставной вывод fpkg-cli.
- **PlayStation Store и SteamGridDB.** Сопоставление игры и издания, кэш описания, данные по языкам, сохранение обложек и фонов. Сетевые сценарии тестируются на подставных ответах.
- **Обновления.** Разбор XML и JSON, переход на ProsperoPatches или OrbisPatches, история и отображение совместимости. Отдельно проверяются маршрутизация TLS для PS5, отклонение изменённого сертификата, раздельный учёт `app_tag` и `ac_tag` и сохранение версий DLC в резервной копии.

## Источники оформления и обновлений

- Официальное оформление и метаданные игр предоставляет [PlayStation Store](https://store.playstation.com/).
- Дополнительные обложки и фоны доступны через [SteamGridDB API v2](https://www.steamgriddb.com/api/v2).
- Для истории и совместимости патчей используются [ProsperoPatches](https://prosperopatches.com/) для PS5 и [OrbisPatches](https://orbispatches.com/) для PS4.
- Комплектный публичный сертификат **SCEI DNAS Root 05** сверяется с SHA‑256 `51d5a7833f67f1d1c6212f75997e4b83dada0f7910ba4b5a3fa4e9b7b9bc827c`. [Исходный DER](https://github.com/quer3q/ps5-dump-forge/blob/main/crates/ps5-dump-forge-updater/src/scei-dnas-root-05.der)
