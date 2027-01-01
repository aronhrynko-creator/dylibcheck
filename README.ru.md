# dylibcheck

Проверяет библиотеки Mac-программы, нужную им версию macOS и архитектуры (arm64, Intel), чтобы до выпуска узнать, запустится ли программа на чужом Mac.

[English](README.md) · Русский

У вас программа работает, а у всех остальных падает. Чаще всего причина одна из трёх:

- Она до сих пор берёт библиотеку из Homebrew или из папки сборки. На вашем Mac этот файл есть, на чужих нет.
- Заявлена macOS 13, а одна библиотека внутри собрана для macOS 15.
- Программа универсальная, а у одной библиотеки нет части для Intel.

dylibcheck находит всё это за секунду-две. Она только читает файлы: программу не запускает и не меняет.

## Пример

`PhotoBox.app` — маленький образец со всеми тремя ошибками. Его можно собрать самому: `python3 tests/make_samples.py samples`. Сообщения программы на английском.

```
$ dylibcheck PhotoBox.app
Checked PhotoBox.app: 4 binaries, arm64 + x86_64, macOS 13.0 or later

ERROR  Library outside the app: /opt/homebrew/opt/tesseract/lib/libtesseract.5.dylib  [external-library]
  in    PhotoBox.app/Contents/Frameworks/libscan.dylib (arm64, x86_64)
  path  PhotoBox.app/Contents/MacOS/PhotoBox
        -> PhotoBox.app/Contents/Frameworks/libscan.dylib
        -> /opt/homebrew/opt/tesseract/lib/libtesseract.5.dylib
  why   It comes from Homebrew. On a Mac without it: the app will not start.
  fix   Copy the library into the app. Point the link to the copy: install_name_tool -change /opt/homebrew/opt/tesseract/lib/libtesseract.5.dylib @rpath/libtesseract.5.dylib PhotoBox.app/Contents/Frameworks/libscan.dylib. Then sign the app again.

ERROR  Needs a newer macOS than the app promises  [min-macos]
  in    PhotoBox.app/Contents/Frameworks/libheif.dylib (arm64, x86_64)
  why   Built for macOS 15.0 or later, but the app promises 13.0. On an older Mac it can
        crash at start.
  fix   Rebuild with MACOSX_DEPLOYMENT_TARGET=13.0, or raise LSMinimumSystemVersion.

ERROR  No x86_64 code in a library the app needs  [missing-arch]
  in    PhotoBox.app/Contents/Frameworks/libraw.dylib (x86_64)
  why   libraw.dylib is needed on x86_64, but contains only arm64. The app will not start.
  fix   Build this library for x86_64 too and join the results with lipo -create.

NOT READY: 3 errors, 0 warnings
```

Что здесь написано: библиотека `libtesseract` берётся из Homebrew, `libheif` требует macOS 15 вместо обещанной 13, у `libraw` нет части для Intel. Строка `fix` подсказывает, что делать.

## Как пользоваться

Нужен Python 3.9 или новее. Больше ничего ставить не надо.

```bash
git clone https://github.com/aronhrynko-creator/dylibcheck
python3 dylibcheck/run.py MyApp.app
```

Чтобы появилась команда `dylibcheck`: `pipx install git+https://github.com/aronhrynko-creator/dylibcheck`.

```bash
dylibcheck MyApp.app                                # программа
dylibcheck MyApp.dmg                                # образ диска
dylibcheck dist/                                    # папка с программами и библиотеками
dylibcheck MyApp.app --require-arch arm64,x86_64    # должна быть универсальной
dylibcheck MyApp.app --min-macos 12.0               # сверить Info.plist со своим обещанием
dylibcheck MyApp.app --ignore '*/sqldrivers/*'      # пропустить файлы или библиотеки
dylibcheck MyApp.app --json                         # для других программ
```

| Код выхода | Значение |
|---|---|
| 0 | Ошибок нет. Могут быть предупреждения, `--strict` считает их ошибками |
| 1 | Найдены проблемы |
| 2 | Проверить не удалось: неверный путь, битый образ, нечего проверять |

## GitHub Action

```yaml
permissions:
  contents: read

steps:
  # ... сборка программы ...
  - uses: aronhrynko-creator/dylibcheck@v0.1.0
    with:
      path: build/MyApp.app
      require-arch: arm64,x86_64
```

Другие параметры: `min-macos`, `ignore` (по одному шаблону в строке), `strict`, `json-file`. Секреты не нужны. `.app` можно проверять и на машинах с Linux, `.dmg` только на macOS.

## Что она находит

| Код | Уровень | Значение |
|---|---|---|
| `external-library` | ошибка | Библиотека берётся снаружи: Homebrew, MacPorts, папка пользователя и так далее |
| `missing-library` | ошибка | Библиотеки нет в программе или она лежит не там, где её будет искать macOS |
| `min-macos` | ошибка | Часть программы собрана для более новой macOS, чем обещано |
| `missing-arch` | ошибка | У библиотеки нет архитектуры, которая есть у программы |
| `relative-path` | ошибка | Путь к библиотеке зависит от текущей папки |
| `no-system-library` | ошибка | Путь системный, но такой библиотеки в macOS нет |
| `outside-symlink` | ошибка | Библиотека или дополнение в программе на деле ссылка на другое место (для прочих файлов предупреждение) |
| `missing-executable` | ошибка | В Info.plist указана главная программа, которой нет |
| `load-order` | предупреждение, заметка | Путь неверный, но библиотека загружается раньше. Заметка, если устроить это может только сама программа |
| `fixed-location` | предупреждение | Работает, только пока программа лежит в одной папке |
| `damaged-file`, `unreadable` | предупреждение | Эту часть проверить не удалось |
| `leftover-rpath`, `no-minimum` | заметка | Стоит прибрать |
| `weak-missing` | заметка | Необязательной библиотеки нет в программе |
| `not-checked` | заметка | Минимальная версия кода для Mac Catalyst и iOS не сравнивается |

Заметки не влияют на результат. Их число видно в последней строке, а сами они с `--verbose`.

Дополнения и вспомогательные программы для запуска не нужны, поэтому их проблемы чаще всего предупреждения. Но библиотека из Homebrew и там считается ошибкой: эта функция у пользователей работать не будет. Дополнение считается исправным, если хотя бы одна программа внутри может загрузить его целиком. Два исключения: необязательные (weak) ссылки и дополнения Qt для баз данных в папке `sqldrivers`, которые часто лежат в программе без дела.

## Почему не просто `otool -L | grep homebrew`?

Это работает до первой ложной тревоги или первого пропуска:

- `otool -L` первой строкой печатает имя самой библиотеки. Путь Homebrew там безвреден.
- `@rpath` ищется по путям всей цепочки загрузки, а не одного файла.
- Уже загруженная библиотека подходит по имени, даже если путь неверный.
- Необязательная ссылка может вести в никуда, но если библиотека есть, она должна загрузиться целиком.
- Библиотека `x86_64h` не подходит программе `x86_64`: под Rosetta macOS её не примет.
- Apple Silicon начинается с macOS 11, поэтому обещание 10.13 для него не ошибка.

dylibcheck учитывает эти правила. Её тесты собирают сотни случайных программ, запускают их и сравнивают результат с прогнозом.

## Чего она не умеет

- Не заменяет проверку на чистом Mac и нотаризацию Apple.
- Не видит библиотеки, путь к которым программа составляет на ходу (`dlopen`). Если такой файл лежит внутри программы, его собственные ссылки всё равно проверяются.
- «Собрано для более новой macOS» не всегда означает падение. Это значит, что работу никто не обещал.
- Системные библиотеки сверяет только с тем Mac, где идёт проверка, а не со старыми macOS. На Linux их не проверяет.
- Если дополнение рассчитывает, что программа сама заранее откроет другую библиотеку, это только заметка: порядок снаружи не виден.
- Не открывает файлы внутри других файлов (zip, asar, однофайловые программы PyInstaller).
- Ничего не чинит. Она показывает команду, решаете вы.

## Безопасность

- Без сети, без прав администратора, без сбора данных, ничего не хранит.
- Разбор файлов Mach-O написан с нуля на Python. Запускается только `hdiutil`, штатная программа macOS для образов, и только для `.dmg`.
- `.dmg` открывается только для чтения, без окна Finder, и всегда закрывается, в том числе после ошибки или Ctrl-C (помешать может только принудительное завершение). Если он был подключён раньше, он останется подключённым.
- Зашифрованные образы не открывает. Для образов с лицензионным соглашением нужен `--accept-license`.
- О ссылках и `..`, которые ведут наружу, сообщает, но по ним не ходит. Вне программы смотрит только в системные папки библиотек: есть ли там нужная.
- Странные имена файлов печатает как безвредный текст.

## Тесты

```bash
python3 tests/run_all.py
```

Части, которым нужны macOS и clang, на других системах пропускаются.

## Лицензия

[MIT](LICENSE)
